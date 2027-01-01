"""MCP routing and authentication before the SDK reads a request body."""
import asyncio
from contextlib import asynccontextmanager
import json
import logging
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

pytest.importorskip("mcp")

from fakes import limited
from mcp_fixture import QA_TOOL, TOOL, URL, VERSION, authenticate, wire
from mcp import types
from rag_api import main
from rag_api.adapters.mcp import endpoint
from rag_api.contracts.common import trace_id
from rag_api.contracts.qa import QARequest
from rag_api.contracts.common import ApiError
from rag_api.contracts.search import SearchRequest
from rag_shared import account_state

pytestmark = pytest.mark.usefixtures("open_accounts")


@pytest.fixture
def fixture(monkeypatch):
    @asynccontextmanager
    async def lifespan(app):
        app.state.active_pack = "it_service"
        app.state.settings_snapshot = limited(max_body_bytes=1024)
        yield

    monkeypatch.setattr(main, "lifespan", lifespan)
    validator = AsyncMock(side_effect=AssertionError("invalid transport reached the tool"))
    monkeypatch.setattr(endpoint, "run_search", validator)
    qa = AsyncMock(side_effect=AssertionError("rejected QA reached the service"))
    monkeypatch.setattr(endpoint, "run_qa", qa)
    auth = AsyncMock(side_effect=authenticate)
    app = main.create_app(auth_resolver=auth, mcp_auth_resolver=auth)
    app.state.rate_limiter = SimpleNamespace(consume=AsyncMock())

    def run(scenario, peer="127.0.0.1"):
        async def go():
            transport = httpx.ASGITransport(app=app, client=(peer, 33200), raise_app_exceptions=False)
            async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9000") as client:
                await scenario(client)
        asyncio.run(go())
        validator.assert_not_awaited()
        qa.assert_not_awaited()
        app.state.rate_limiter.consume.assert_not_awaited()

    return run, auth


def test_mcp_requires_one_modern_protocol_header_and_post(fixture, monkeypatch):
    run, auth = fixture
    forwarded = []
    handle = endpoint.StreamableHTTPSessionManager.handle_request

    async def observe(manager, scope, receive, send):
        forwarded.append([value.decode() for key, value in scope["headers"] if key == b"mcp-protocol-version"])
        await handle(manager, scope, receive, send)

    monkeypatch.setattr(endpoint.StreamableHTTPSessionManager, "handle_request", observe)

    async def scenario(client):
        for method in ("GET", "DELETE"):
            resp = await client.request(method, URL)
            assert resp.status_code == 405 and resp.headers["Allow"] == "POST"
        body, headers = wire("tools/list")
        base = {k: v for k, v in headers.items() if k != "MCP-Protocol-Version"}
        consumed = False

        async def unread():
            nonlocal consumed
            consumed = True
            yield json.dumps(body).encode()

        for versions, code in (
            ([], types.HEADER_MISMATCH),
            ([VERSION, VERSION], types.HEADER_MISMATCH),
            (["2025-11-25", VERSION], types.HEADER_MISMATCH),
            (["2025-11-25"], types.UNSUPPORTED_PROTOCOL_VERSION),
            (["2099-01-01"], types.UNSUPPORTED_PROTOCOL_VERSION),
        ):
            resp = await client.post(URL, content=unread(),
                                     headers=[*base.items(), *(("MCP-Protocol-Version", v) for v in versions)])
            assert resp.status_code == 400 and resp.headers["Cache-Control"] == "no-store"
            assert "Mcp-Session-Id" not in resp.headers and resp.headers["Content-Type"] == "application/json"
            payload = resp.json()
            assert set(payload) == {"jsonrpc", "error"} and payload["jsonrpc"] == "2.0"
            error = types.ErrorData.model_validate(payload["error"])
            assert error.code == code
            if code == types.UNSUPPORTED_PROTOCOL_VERSION:
                assert error.data == {"requested": versions[0], "supported": [VERSION]}
            else:
                assert "data" not in payload["error"]
            assert not consumed
        body["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] = "2025-11-25"
        res = await client.post(URL, json=body, headers=headers)
        assert res.status_code == 400 and res.json()["error"]["code"] == -32020
        invalid_json = await client.post(URL, content=b"{", headers=headers)
        assert invalid_json.status_code == 400 and invalid_json.json()["error"]["code"] == -32700

    run(scenario)
    assert auth.await_count == 7
    assert forwarded == [[VERSION], [VERSION]]


def test_mcp_auth_callback_cannot_read_the_sdk_body(fixture):
    run, auth = fixture
    seen = []
    consumed = False

    async def reads_body(request):
        seen.append((request.headers["MCP-Protocol-Version"], request.app.state.active_pack,
                     request.client.host, trace_id(request)))
        await request.body()
        raise AssertionError("auth callback received request bytes")

    auth.side_effect = reads_body

    async def scenario(client):
        body, headers = wire(arguments={"query": "synthetic private input"})

        async def unread():
            nonlocal consumed
            consumed = True
            yield json.dumps(body).encode()

        response = await client.post(URL, content=unread(), headers=headers)
        assert response.status_code == 503 and response.headers["Cache-Control"] == "no-store"
        assert seen == [(VERSION, "it_service", "127.0.0.1", response.json()["error"]["trace_id"])]
        assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert "synthetic private input" not in response.text
        assert not consumed

    run(scenario)
    auth.assert_awaited_once()


def test_mcp_sdk_origin_host_and_declared_or_split_request_limit(fixture):
    run, auth = fixture

    async def scenario(client):
        body, headers = wire("server/discover")
        for key, value, status in (("Host", "outside.invalid:9000", 421), ("Origin", "http://outside.invalid", 403)):
            resp = await client.post(URL, json=body, headers=headers | {key: value})
            assert resp.status_code == status and resp.headers["Cache-Control"] == "no-store"
        ok = await client.post(URL, json=body, headers=headers | {"Origin": "http://127.0.0.1:9000"})
        assert ok.status_code == 200 and ok.json()["result"]["supportedVersions"] == [VERSION]
        assert "Mcp-Session-Id" not in ok.headers and ok.headers["Cache-Control"] == "no-store"

        large = json.dumps(body).encode() + b" " * 1100
        declared = await client.post(URL, content=large, headers=headers)
        assert declared.status_code == 413 and "Content-Length" in declared.request.headers
        assert declared.headers["Cache-Control"] == "no-store"

        async def pieces():
            yield large[:600]
            yield large[600:]

        split = await client.post(URL, content=pieces(), headers=headers)
        assert split.status_code == 413 and "Content-Length" not in split.request.headers
        assert "Transfer-Encoding" in split.request.headers and split.headers["Cache-Control"] == "no-store"

    run(scenario)
    assert auth.await_count == 5


def test_mcp_body_limit_follows_the_running_setting(fixture):
    """시작할 때 SDK 에 준 값이 아니라 요청이 고정한 판의 max_body_bytes 로 끊음. 413 은 SDK 의 지금 모양 그대로."""
    run, _ = fixture

    async def scenario(client):
        body, headers = wire("server/discover")
        app = client._transport.app
        raw = json.dumps(body).encode()

        async def pieces(data):
            yield data[:600]
            yield data[600:]

        for limit in (1024, 4096, 600):
            app.state.settings_snapshot = limited(max_body_bytes=limit)
            for size, status in ((limit, 200), (limit + 1, 413)):
                data = raw + b" " * (size - len(raw))
                for content in (data, pieces(data)):
                    res = await client.post(URL, content=content, headers=headers)
                    assert res.status_code == status, (limit, size, res.text)
                    assert res.headers["Cache-Control"] == "no-store"
                    assert status == 200 or res.text == "Request body too large"

    run(scenario)


def test_mcp_tool_arguments_follow_the_running_setting(fixture, monkeypatch):
    """도구 인자 검사도 요청이 고정한 판으로(SDK 가 다른 작업에서 불러도)."""
    run, _ = fixture
    seen = []

    async def reached(request, actor, body, tid):
        seen.append(len(getattr(body, "query", None) or body.question))
        raise ApiError(503, "SERVICE_UNAVAILABLE", "여기까지만")

    monkeypatch.setattr(endpoint, "run_search", reached)
    monkeypatch.setattr(endpoint, "run_qa", reached)
    monkeypatch.setattr(endpoint, "limits_scope", spy := Mock(side_effect=endpoint.limits_scope))

    async def scenario(client):
        app = client._transport.app
        for tool, field, name in ((TOOL, "query", "search_query_max_chars"), (QA_TOOL, "question", "qa_question_max_chars")):
            for limit, length, code in ((3, 3, "SERVICE_UNAVAILABLE"), (3, 4, "VALIDATION_FAILED"), (900, 900, "SERVICE_UNAVAILABLE")):
                app.state.settings_snapshot = limited(**{name: limit})
                body, headers = wire(tool=tool, token="fin", arguments={field: "가" * length})
                res = await client.post(URL, json=body, headers=headers)
                result = json.loads(res.json()["result"]["content"][0]["text"])
                assert result["error"]["code"] == code, (tool, limit, length)


    run(scenario)
    assert seen == [3, 900, 3, 900] and spy.call_count == 6


def test_mcp_rejects_non_loopback_peer_before_auth(fixture):
    run, auth = fixture

    async def scenario(client):
        body, headers = wire("tools/list")
        response = await client.post(URL, json=body, headers=headers | {"X-Forwarded-For": "127.0.0.1"})
        assert response.status_code == 403 and response.headers["Cache-Control"] == "no-store"

    run(scenario, peer="192.0.2.1")
    auth.assert_not_awaited()


def test_mcp_checks_credentials_and_bound_subject_before_input_or_service(fixture, monkeypatch, caplog):
    run, auth = fixture
    validation = AsyncMock(side_effect=AssertionError("invalid auth reached model validation"))
    monkeypatch.setattr(SearchRequest, "model_validate", validation)
    traces = {}

    async def scenario(client):
        body, headers = wire(arguments={"query": ""})
        for removed, extra, status, code in (
            ("Authorization", [], 401, "UNAUTHENTICATED"),
            ("Authorization", [("Authorization", "Bearer synthetic-invalid-system")], 401, "UNAUTHENTICATED"),
            (None, [("Authorization", "Bearer synthetic-system-alt")], 401, "UNAUTHENTICATED"),
            (None, [("X-User-Token", "expired")], 401, "UNAUTHENTICATED"),
            (None, [("X-User-Token", "")], 401, "UNAUTHENTICATED"),
            (None, [("X-User-Token", "fin"), ("X-User-Token", "hr")], 401, "UNAUTHENTICATED"),
            (None, [("X-Fixture-User-Result", "yes")], 401, "UNAUTHENTICATED"),
            (None, [("X-User-Token", "system-result")], 401, "UNAUTHENTICATED"),
            (None, [("X-User-Token", "inactive")], 403, "ACCOUNT_INACTIVE"),
            (None, [("X-User-Token", "bad-pack")], 503, "SERVICE_UNAVAILABLE"),
            (None, [("X-User-Token", "missing-id")], 503, "SERVICE_UNAVAILABLE"),
            (None, [("X-User-Token", "provider-down")], 503, "SERVICE_UNAVAILABLE"),
            (None, [("X-User-Token", "provider-connect")], 503, "SERVICE_UNAVAILABLE"),
            # 인증 모듈의 HTTPException(401) 은 REST 와 같은 401 · UNAUTHENTICATED(묶음 C 계획 8절, MCP 명세 :20)
            (None, [("X-User-Token", "provider-http-401")], 401, "UNAUTHENTICATED"),
        ):
            r = await client.post(URL, json=body, headers=[*((k, v) for k, v in headers.items() if k != removed), *extra])
            assert r.status_code == status, r.text
            assert r.json()["error"]["code"] == code and "diagnostic" not in r.text
            assert r.headers["Cache-Control"] == "no-store"
            assert r.headers.get("WWW-Authenticate") == ("Bearer" if status == 401 else None)
            traces[extra[-1][1] if extra else removed] = r.json()["error"]["trace_id"]

    with caplog.at_level(logging.ERROR, logger="rag_shared.errors"):
        run(scenario)
    validation.assert_not_called()
    assert auth.await_count == 12
    # 503 마다 원인 로그 한 줄(인증 제공자의 일반 예외, 검사에 막힘), 응답과 같은 trace_id
    assert sorted((rec.trace_id, rec.code, type(rec.exc_info[1]).__name__) for rec in caplog.records) == sorted([
        (traces["bad-pack"], "CheckFailed", "CheckFailed"),
        (traces["missing-id"], "CheckFailed", "CheckFailed"),
        (traces["provider-down"], "RuntimeError", "RuntimeError"),
        (traces["provider-connect"], "ConnectError", "ConnectError")])


def test_an_expired_person_is_stopped_and_the_system_token_is_not_asked(fixture, monkeypatch):
    run, _ = fixture
    read = AsyncMock(return_value={"approved": True, "expired": True, "access_end_date": date(2027, 1, 1)})
    monkeypatch.setattr(account_state, "read_account", read)

    async def scenario(client):
        body, headers = wire(method="tools/list")
        r = await client.post(URL, json=body, headers={**headers, "X-User-Token": "fin"})
        assert (r.status_code, r.json()["error"]["code"]) == (403, "ACCOUNT_EXPIRED")
        read.assert_awaited_once()
        assert (await client.post(URL, json=body, headers=headers)).status_code == 200
        read.assert_awaited_once()
    run(scenario)


def test_qa_tool_enforces_active_before_validating_arguments(fixture, monkeypatch):
    run, _ = fixture
    validate = AsyncMock(side_effect=AssertionError("unauthorized request reached QA input validation"))
    monkeypatch.setattr(QARequest, "model_validate", validate)

    async def scenario(client):
        for token, status, code in (
            (None, 401, "UNAUTHENTICATED"),
            ("pending", 403, "ACCOUNT_PENDING"),
            ("revision", 403, "ACCOUNT_PENDING"),
            ("rejected", 403, "ACCOUNT_REJECTED"),
            ("inactive", 403, "ACCOUNT_INACTIVE"),
            ("expired", 401, "UNAUTHENTICATED"),
        ):
            for arguments in ({}, {"question": [], "doc_ids": False}):
                body, headers = wire(tool=QA_TOOL, token=token, arguments=arguments)
                mcp = await client.post(URL, json=body, headers=headers)
                rest = await client.post("/api/v1/qa/answers", json=arguments, headers=headers)
                assert rest.status_code == status and rest.json()["error"]["code"] == code
                assert rest.headers["Cache-Control"] == mcp.headers["Cache-Control"] == "no-store"
                result = mcp.json()
                if token in ("inactive", "expired"):
                    assert mcp.status_code == status and result["error"]["code"] == code
                else:
                    assert mcp.status_code == 200 and result["result"]["isError"] is True
                    assert json.loads(result["result"]["content"][0]["text"])["error"]["code"] == code

    run(scenario)
    validate.assert_not_called()



def test_mcp_tools_list_and_rest_openapi_contract(fixture):
    run, auth = fixture

    async def scenario(client):
        body, headers = wire("tools/list")
        response = await client.post(URL, json=body, headers=headers)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert "Mcp-Session-Id" not in response.headers
        tools = response.json()["result"]["tools"]
        assert [tool["name"] for tool in tools] == [TOOL, QA_TOOL]
        assert [tool["inputSchema"]["required"] for tool in tools] == [["query"], ["question"]]

        schema = tools[1]["outputSchema"]
        assert schema["type"] == "object"
        assert schema["discriminator"]["propertyName"] == "result"
        mapping = schema["discriminator"]["mapping"]
        assert set(mapping) == {"answered", "insufficient_evidence", "fallback_excerpts"}
        assert {branch["$ref"] for branch in schema["oneOf"]} == set(mapping.values())
        for result, ref in mapping.items():
            branch = schema["$defs"][ref.removeprefix("#/$defs/")]
            assert branch["properties"]["result"]["const"] == result

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.create_app()),
                                     base_url=str(client.base_url)) as default_client:
            default_openapi = await default_client.get("/openapi.json")
        enabled_openapi = await client.get("/openapi.json")
        assert default_openapi.status_code == enabled_openapi.status_code == 200
        assert URL not in enabled_openapi.json()["paths"]
        assert default_openapi.content == enabled_openapi.content

    run(scenario)
    auth.assert_awaited_once()


def test_qa_tool_schema_and_validation_enforce_strict_from_ojt(fixture):
    run, _ = fixture

    async def scenario(client):
        listed_body, listed_headers = wire("tools/list")
        listed = await client.post(URL, json=listed_body, headers=listed_headers)
        assert listed.status_code == 200
        qa_schema = listed.json()["result"]["tools"][1]["inputSchema"]
        assert qa_schema["properties"]["from_ojt"] == {"default": False, "title": "From Ojt", "type": "boolean"}
        assert "from_ojt" not in qa_schema["required"]

        for bad in ("true", "false", 1, 0, None):
            body, headers = wire(tool=QA_TOOL, token="fin", arguments={"question": "출장비 정산", "from_ojt": bad})
            res = await client.post(URL, json=body, headers=headers)
            assert res.status_code == 200 and res.headers["Cache-Control"] == "no-store"
            payload = res.json()["result"]
            assert payload["isError"] is True
            assert json.loads(payload["content"][0]["text"])["error"]["code"] == "VALIDATION_FAILED"

    run(scenario)
