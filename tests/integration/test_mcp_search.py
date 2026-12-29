"""MCP SDK loopback tests against the APP and a disposable v2.3 PostgreSQL instance."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date
import hashlib
import hmac
import json
import socket
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
import uvicorn
import yaml

pytest.importorskip("mcp")

import httpx2
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from integration_common import FakeEmbedder
from mcp import ClientSession, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp_fixture import FIN, HR, QA_TOOL, SYSTEM, SYSTEM_ALT, TOOL, URL, VERSION, authenticate, wire
from test_api_rate_limits import KEY, isolated_db, sample

from rag_api import main
from rag_api.contracts.search import SearchRequest, SearchResponse
from rag_api.search import service
from rag_shared.rate_settings import startup_settings
from rag_shared.policy_settings import DEFAULTS

REST = "/api/v1/search/documents"
QUERY = {"query": "회사 규정 출장비 정산 기준"}


@pytest.fixture
def app_settings(monkeypatch, engines_up):
    for key, value in {
        "ACTIVE_PACKS": "base,it_service", "VECTOR_CHANNEL_ENABLED": "true",
        "EMBED_BASE_URL": "http://127.0.0.1:1/v1", "LLM_BASE_URL": "", "LLM_PROVIDER": "compatible",
        "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(), "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(service, "today_kst", lambda: date(2026, 12, 5))
    embed = FakeEmbedder()
    llm = Mock(side_effect=AssertionError("search must not use the generation LLM"))
    monkeypatch.setattr(main, "OpenAIEmbeddingClient", lambda *args: embed)
    monkeypatch.setattr(main, "_embeds_as_promised", lambda *args: True)  # 가짜 임베딩이라 모델은 확인하지 않음(test_embed_check.py)
    monkeypatch.setattr(main, "LLMClient", llm)
    startup_settings.cache_clear()
    yield embed, llm
    startup_settings.cache_clear()


@asynccontextmanager
async def serve(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, ws="none", proxy_headers=False,
                                               lifespan="on", log_config=None))  # 로그 수준 · 설정을 주면 uvicorn 이 프로세스 전체의 로거를 바꾸고 되돌리지 않음
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(8):
                while not server.started:
                    if task.done():
                        await task
                        raise AssertionError("APP exited before startup")
                    await asyncio.sleep(0.01)
            yield f"http://{host}:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 8)


@asynccontextmanager
async def sdk(base_url):
    observed = []

    async def capture(response):
        observed.append((response.request, response.status_code, response.headers))

    async with httpx2.AsyncClient(headers=SYSTEM, trust_env=False, event_hooks={"response": [capture]}) as http:
        async with streamable_http_client(base_url + URL, http_client=http, terminate_on_close=False) as streams:
            async with ClientSession(*streams, read_timeout_seconds=5) as session:
                discovery = await session.discover()
                assert discovery.supported_versions == [VERSION] and discovery.capabilities.tools is not None
                listed = await session.list_tools()
                assert [tool.name for tool in listed.tools] == [TOOL, QA_TOOL]
                tool = listed.tools[0]
                assert tool.input_schema == SearchRequest.model_json_schema() and tool.output_schema == SearchResponse.model_json_schema()
                yield session, http, observed


def auth_headers(token=None, system=SYSTEM):
    return system if token is None else system | {"X-User-Token": token}


def set_identity(http, token=None, system=SYSTEM):
    http.headers.update(system)
    http.headers.pop("X-User-Token", None)
    if token is not None:
        http.headers["X-User-Token"] = token


def success(result):
    assert not result.is_error
    body = result.structured_content
    assert json.loads(result.content[0].text) == body and body["trace_id"].startswith("req-")
    return body


def error(result, code):
    assert result.is_error and result.structured_content is None
    body = json.loads(result.content[0].text)["error"]
    assert body["code"] == code and body["trace_id"].startswith("req-")
    assert "synthetic diagnostic" not in json.dumps(body)
    return body


def no_trace(body):
    return {key: value for key, value in body.items() if key != "trace_id"}


async def grant_reads(conn):
    await conn.execute("""
        GRANT SELECT ON department, document, document_version, chunk, ontology_concept, ontology_relation_type,
                        knowledge_assertion, law_reference, law_chunk TO rag_app
    """)


def test_sdk_search_matches_rest_acl_pack_and_fallback(test_dsn, app_settings, monkeypatch):
    embed, llm = app_settings
    auth = AsyncMock(side_effect=authenticate)
    search = AsyncMock(wraps=service.search_documents)
    monkeypatch.setattr(service, "search_documents", search)

    async def run():
        parsed = urlsplit(test_dsn)
        monkeypatch.setenv("DATABASE_URL", parsed._replace(netloc=f"rag_app@127.0.0.1:{parsed.port}").geturl())
        async with asyncpg.create_pool(test_dsn) as owner:
            await grant_reads(owner)
            await owner.execute("INSERT INTO user_account (user_id, login_id, name, dept_code, status) VALUES ($1, 'mcp-fin', 'mcp', 'FIN', 'active') ON CONFLICT DO NOTHING", FIN)
            app = main.create_app(auth_resolver=authenticate, mcp_auth_resolver=auth)
            async with serve(app) as base_url, sdk(base_url) as (client, mcp_http, wire_log), (
                httpx.AsyncClient(base_url=base_url, trust_env=False)
            ) as rest:
                assert tuple(await app.state.pool.fetchrow("SELECT session_user,current_user")) == ("rag_app", "rag_app")
                assert auth.await_count == 2  # discover and tools/list

                async def parity(data):
                    set_identity(mcp_http, "fin")
                    mcp_result = success(await client.call_tool(TOOL, data))
                    rest_response = await rest.post(REST, json=data, headers=auth_headers("fin"))
                    assert rest_response.status_code == 200
                    assert no_trace(mcp_result) == no_trace(rest_response.json())
                    return mcp_result

                full = await parity(QUERY)
                ids = {d["doc_id"] for d in full["documents"]}
                assert "T-FIN" in ids and not ids & {"T-HR", "T-HR-SAL", "T-ECO", "T-BENCH"}
                assert full["active_pack"] == "it_service" and full["related_laws"]
                assert all(d["snippets"] for d in full["documents"])
                assert no_trace(await parity(QUERY | {"user_id": str(HR), "dept_code": "HR"})) == no_trace(full)
                assert (await parity({"query": "시험약어"}))["term_cards"][0]["concept_id"] == "CON-XX-901"
                filtered = await parity({"query": "인사 규정", "dept_filter": ["HR"]})
                assert filtered["documents"] == [] and filtered["notices"][0]["title"] == "인사 규정"
                first = await parity(QUERY | {"limit": 1})
                assert first["next_cursor"]
                second = await parity(QUERY | {"limit": 1, "cursor": first["next_cursor"]})
                assert second["documents"] and second["related_laws"] == []
                assert [r["doc_id"] for r in (await parity(QUERY | {"include_benchmark": True}))["reference_cases"]] == ["T-BENCH"]
                embed.fail = ConnectionError("fake embedding unavailable")
                assert (await parity(QUERY))["status"]["reason_codes"] == ["EMBEDDING_UNAVAILABLE"]
                embed.fail = None

                # Follow-up calls on the same session use credentials from each HTTP request.
                set_identity(mcp_http)
                system = success(await client.call_tool(TOOL, QUERY))
                system_docs = {d["doc_id"] for d in system["documents"]}
                assert {"T-PUB", "T-ALL"} <= system_docs and not (system_docs & {"T-FIN", "T-HR", "T-ECO"})
                cards = success(await client.call_tool(TOOL, {"query": "시험약어"}))["term_cards"]
                assert cards[0]["concept_id"] == "CON-XX-901"  # this fixture concept is ALL_EMP
                assert success(await client.call_tool(TOOL, {"query": "연봉밴드"}))["term_cards"] == []
                for token in ("pending", "revision", "rejected"):
                    set_identity(mcp_http, token)
                    docs = {d["doc_id"] for d in success(await client.call_tool(TOOL, QUERY))["documents"]}
                    assert "T-PUB" in docs and not docs & {"T-FIN", "T-ALL", "T-HR"}
                counts = search.await_count
                for token in ("expired", "inactive"):
                    set_identity(mcp_http, token)
                    before = len(wire_log)
                    with pytest.raises(MCPError):  # SDK surfaces a rejected transport response to its caller.
                        await client.call_tool(TOOL, QUERY)
                    assert len(wire_log) == before + 1
                    assert wire_log[-1][1] == (401 if token == "expired" else 403)
                del mcp_http.headers["Authorization"]
                with pytest.raises(MCPError):
                    await client.call_tool(TOOL, QUERY)
                assert wire_log[-1][1] == 401
                assert search.await_count == counts

                set_identity(mcp_http, "fin")
                error(await client.call_tool(TOOL, {"query": ""}), "VALIDATION_FAILED")
                assert search.await_count == counts
                error(await client.call_tool(TOOL, QUERY | {"cursor": "invalid"}), "VALIDATION_FAILED")
                assert (await rest.post(REST, json=QUERY | {"cursor": "invalid"}, headers=auth_headers("fin"))).status_code == 422

                search.side_effect = asyncpg.PostgresConnectionError("synthetic diagnostic: service DB")
                error(await client.call_tool(TOOL, QUERY), "SERVICE_UNAVAILABLE")
                assert (await rest.post(REST, json=QUERY, headers=auth_headers("fin"))).status_code == 503
                search.side_effect = None
                await owner.execute("REVOKE SELECT ON document FROM rag_app")
                error(await client.call_tool(TOOL, QUERY), "INTERNAL_ERROR")
                assert (await rest.post(REST, json=QUERY, headers=auth_headers("fin"))).status_code == 500
                assert all(req.method == "POST" and req.headers.get_list("MCP-Protocol-Version") == [VERSION]
                           and hdr["Cache-Control"] == "no-store" and "Mcp-Session-Id" not in hdr
                           and hdr["Content-Type"].startswith("application/json") for req, _, hdr in wire_log)
                methods = [req.headers["Mcp-Method"] for req, _, _ in wire_log]
                assert methods[:2] == ["server/discover", "tools/list"] and set(methods[2:]) == {"tools/call"}

                before = search.await_count
                auth_before = auth.await_count
                rpc, headers = wire(arguments=QUERY, token="fin")
                limit = DEFAULTS["request_limits"].max_body_bytes
                over_limit = json.dumps(rpc).encode() + b" " * limit
                declared = await rest.post(URL, content=over_limit, headers=headers)
                assert declared.status_code == 413 and "Content-Length" in declared.request.headers

                async def pieces():
                    yield over_limit[:limit]
                    yield over_limit[limit:]

                split = await rest.post(URL, content=pieces(), headers=headers)
                assert split.status_code == 413 and "Content-Length" not in split.request.headers
                assert split.headers["Cache-Control"] == declared.headers["Cache-Control"] == "no-store"
                assert search.await_count == before
                assert auth.await_count == auth_before + 2
            llm.assert_not_called()

    asyncio.run(run())


def test_sdk_and_rest_share_minute_day_and_system_quota(app_settings, monkeypatch, tmp_path):
    policy_file = tmp_path / "limits.yaml"
    policy = sample(burst=2, day=3, minute_seconds=3600)
    policy_file.write_text(yaml.safe_dump(policy.model_dump(mode="json")))
    monkeypatch.setenv("RAG_API_LIMITS_FILE", str(policy_file))
    monkeypatch.setenv("RAG_RATE_LIMIT_KEY", KEY.hex())
    search = AsyncMock(wraps=service.search_documents)
    monkeypatch.setattr(service, "search_documents", search)

    async def run():
        async with isolated_db() as db:
            await grant_reads(db.owner)
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_app"))
            app = main.create_app(auth_resolver=authenticate, mcp_auth_resolver=authenticate)
            async with serve(app) as base_url, sdk(base_url) as (client, mcp_http, _), (
                httpx.AsyncClient(base_url=base_url, trust_env=False)
            ) as rest:
                empty = {"query": "syntheticemptylookup"}

                async def web(token="fin"):
                    return await rest.post(REST, json=empty, headers=auth_headers(token))

                async def mcp_call(token="fin", system=SYSTEM):
                    set_identity(mcp_http, token, system)
                    return await client.call_tool(TOOL, empty)

                set_identity(mcp_http, "fin")
                error(await client.call_tool(TOOL, {"query": ""}), "VALIDATION_FAILED")
                rpc, hdr = wire(arguments=empty, token="system-result")
                assert (await rest.post(URL, json=rpc, headers=hdr)).status_code == 401
                assert await db.owner.fetchval("SELECT count(*) FROM api_rate.counter") == 0 and search.await_count == 0

                assert (await web()).status_code == 200
                assert success(await mcp_call())["documents"] == []
                minute = error(await mcp_call(), "RATE_LIMITED")["retry_after"]
                blocked = await web()
                assert blocked.status_code == 429 and abs(int(blocked.headers["Retry-After"]) - minute) <= 1 and minute > 0
                assert search.await_count == 2

                key = hmac.digest(KEY, f"user:{FIN}".encode(), "sha256").hex()
                await db.owner.execute("""
                    UPDATE api_rate.counter SET state = jsonb_set(state, '{usage,search,minute,0}', '0')
                    WHERE subject_key = $1
                """, key)
                success(await mcp_call())
                daily = await web()
                assert daily.status_code == 429
                state = json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter WHERE subject_key=$1", key))
                minute_window, day_window = (state["usage"]["search"][window] for window in ("minute", "day"))
                assert minute_window[1] == 1 and day_window[1] == 3
                now = await db.owner.fetchval("SELECT extract(epoch FROM clock_timestamp())::float8")
                assert abs(int(daily.headers["Retry-After"]) - (day_window[0] - now)) <= 2
                assert search.await_count == 3

                success(await mcp_call("hr"))
                web_res, mcp_res = await asyncio.gather(web("hr"), mcp_call("hr"))
                assert (web_res.status_code == 429) != mcp_res.is_error
                if mcp_res.is_error:
                    assert web_res.status_code == 200
                    assert error(mcp_res, "RATE_LIMITED")["retry_after"] > 0
                else:
                    success(mcp_res)
                    assert int(web_res.headers["Retry-After"]) >= 1
                assert search.await_count == 5

                success(await mcp_call(None))
                success(await mcp_call(None, SYSTEM_ALT))
                assert error(await mcp_call(None, SYSTEM_ALT), "RATE_LIMITED")["retry_after"] > 0
                assert search.await_count == 7
                keys = await db.owner.fetch("SELECT subject_key,state FROM api_rate.counter")
                count = {r["subject_key"]: json.loads(r["state"])["usage"]["search"]["day"][1] for r in keys}
                assert count == {key: 3, hmac.digest(KEY, f"user:{HR}".encode(), "sha256").hex(): 2,
                                 hmac.digest(KEY, b"system:mcp", "sha256").hex(): 2}

                # D1 storage loss happens before calling the search service in either adapter.
                await db.owner.execute("DELETE FROM api_rate.policy")
                error(await mcp_call(), "SERVICE_UNAVAILABLE")
                assert (await web()).status_code == 503 and search.await_count == 7
            app_settings[1].assert_not_called()

    asyncio.run(run())
