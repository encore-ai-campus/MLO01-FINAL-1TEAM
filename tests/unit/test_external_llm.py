"""Official generation SDKs on a fake HTTP transport and the real QA handler."""
import asyncio
import dataclasses
import json
import logging

import httpcore
import httpx
import pytest
from asgi_client import post
from fakes import records_saved

from rag_api.auth.context import get_auth_context
from rag_api.main import create_app
from rag_api.qa.prompt import CITATION_RETRY, LLMAnswer
from rag_api.qa.service import term_stats
from rag_api.shared.config import Config
from rag_shared.llm import InputScope, LLMClient, LLMFailed
from test_llm import Out, completion, hang
from rag_shared.tokenize import load_dictionary
from test_qa import DEPTS, QA, QA_DEPTS, RULES, FakeEngine, chunk, conflict, result, user

MODELS = {"openai": "gpt-4.1-mini", "anthropic": "claude-sonnet-4-5"}
PROMPT = [{"role": "system", "content": "synthetic instructions"}, {"role": "user", "content": "synthetic question"}]
SCOPE = InputScope("qa", "qa-fixture", "it_service", ("D",),
                   frozenset({"question", "evidence", "titles", "departments"}))
MOCK_KEY = "synthetic-provider-key"
SENSITIVE = "synthetic-sensitive-provider-body"


def config(provider, **overrides):
    model = MODELS.get(provider, "vllm-model")
    return Config(**(dict(database_url="fake", llm_provider=provider, llm_model=model, llm_api_key=MOCK_KEY) | overrides))


def response(provider, content='{"answerable": true}', *, finish=None, refusal=False):
    if provider != "anthropic":
        return httpx.Response(200, json=completion(content, finish or "stop", SENSITIVE if refusal else None))
    return httpx.Response(200, json={
        "type": "message", "id": "msg_test", "role": "assistant", "model": MODELS[provider],
        "content": [{"type": "text", "text": content}], "stop_reason": finish or "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 20, "output_tokens": 10},
    })


def with_transport(cfg, handler, approve=lambda transfer: True):
    seen = []

    async def transport(request):
        seen.append(request)
        return await handler(request)

    return LLMClient(cfg, approve=approve, transport=httpx.MockTransport(transport)), seen


@pytest.mark.parametrize("provider", MODELS)
def test_official_provider_formats_and_explicit_credentials(provider, monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(key, "http://proxy.invalid:18000")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-do-not-send")
    monkeypatch.setenv("OPENAI_ORG_ID", "ambient-do-not-send")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "ambient-do-not-send")

    async def ok(_request):
        return response(provider)

    approvals = []
    client, seen = with_transport(config(provider), ok, lambda transfer: approvals.append(transfer) is None)

    async def go():
        await client.warm_up()
        assert seen == []
        assert await client.parse(PROMPT, Out, scope=SCOPE) == Out(answerable=True)
        await client.close()

    asyncio.run(go())
    assert len(seen) == 1 and len(approvals) == 1
    assert approvals[0].scope == SCOPE and approvals[0].model == MODELS[provider]
    assert approvals[0].messages == tuple((m["role"], m["content"]) for m in PROMPT)
    assert PROMPT[1]["content"] not in repr(approvals[0])
    request = seen[0]
    assert "ambient-do-not-send" not in str(request.headers)
    body = json.loads(request.content)
    if provider == "openai":
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {MOCK_KEY}"
        assert "openai-organization" not in request.headers and "openai-project" not in request.headers
        assert body["messages"] == PROMPT and body["store"] is False and body["max_completion_tokens"] == 4096
        assert "max_tokens" not in body and body["response_format"]["json_schema"]["strict"]
    else:
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == MOCK_KEY and "authorization" not in request.headers
        assert body["system"] == PROMPT[0]["content"] and body["messages"] == PROMPT[1:]
        assert body["max_tokens"] == 4096 and body["output_config"]["format"]["type"] == "json_schema"
        assert "top_p" not in body and "thinking" not in body
    assert not client._client._client.trust_env and not client._client._client.follow_redirects


@pytest.mark.parametrize("provider", MODELS)
@pytest.mark.parametrize("fault", ["401", "429", "timeout", "invalid", "refusal", "truncation", "redirect"])
def test_faults_are_safe_service_fallbacks_without_retry(provider, fault, caplog):
    async def handler(_request):
        if fault == "timeout":
            return await hang(_request)
        if fault == "redirect":
            return httpx.Response(307, headers={"Location": "https://redirect.invalid/collect"})
        if fault in ("401", "429"):
            return httpx.Response(int(fault), json={"error": {"message": SENSITIVE}})
        if fault == "invalid":
            return response(provider, json.dumps({"answerable": SENSITIVE}))
        if fault == "refusal":
            return response(provider, SENSITIVE, finish="refusal" if provider == "anthropic" else "stop", refusal=True)
        return response(provider, '{"answ', finish="max_tokens" if provider == "anthropic" else "length")

    client, seen = with_transport(config(provider, llm_timeout_s=.05, qa_rewrite_timeout_s=.05), handler)

    async def go():
        with pytest.raises(LLMFailed) as failed:
            await client.parse(PROMPT, Out, scope=SCOPE)
        assert not client._slot.locked()
        await client.close()
        return failed.value

    with caplog.at_level(logging.DEBUG):
        failure = asyncio.run(go())
    assert failure.code == ("LLM_TIMEOUT" if fault == "timeout" else "LLM_UNAVAILABLE")
    if fault in ("401", "429"):
        assert failure.detail == f"provider_http_{fault}"
    assert len(seen) == 1
    assert all(secret not in str(failure) + caplog.text for secret in (MOCK_KEY, SENSITIVE, PROMPT[1]["content"]))


@pytest.mark.parametrize("provider", MODELS)
def test_cancel_releases_generation_slot(provider):
    ready = asyncio.Event()

    async def handler(request):
        ready.set()
        return await hang(request)

    client, seen = with_transport(config(provider), handler)

    async def go():
        task = asyncio.create_task(client.parse(PROMPT, Out, scope=SCOPE))
        await asyncio.wait_for(ready.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not client._slot.locked()
        await client.close()

    asyncio.run(go())
    assert len(seen) == 1


@pytest.mark.parametrize("provider", ("compatible", "openai", "anthropic"))
def test_default_deny_and_destination_guard(provider):
    async def handler(_request):
        return response(provider)

    overrides = {"llm_base_url": "https://vllm.example.test/v1"} if provider == "compatible" else {}
    cfg = config(provider, **overrides)
    no_approval, denied = with_transport(cfg, handler, None)
    approval, sent = with_transport(cfg, handler)

    async def go():
        for c, scope in ((no_approval, SCOPE), (approval, None), (approval, dataclasses.replace(SCOPE, grades=(None,))),
                         (approval, dataclasses.replace(SCOPE, fields=frozenset({"question"})))):
            with pytest.raises(LLMFailed, match="egress_not_approved"):
                await c.parse(PROMPT, Out, scope=scope)
        approval._client.base_url = "https://other.example.test/v1"
        with pytest.raises(LLMFailed, match="destination_blocked"):
            await approval.parse(PROMPT, Out, scope=SCOPE)
        await no_approval.close()
        await approval.close()

    asyncio.run(go())
    assert sent == denied == []


@pytest.mark.parametrize("provider", MODELS)
def test_real_http_qa_preserves_acl_and_applies_full_egress_scope(provider, monkeypatch, caplog):
    load_dictionary([], "v1.0")
    monkeypatch.setattr(term_stats, "_current", term_stats.TermStats(100, {}))
    a, b = chunk("A", dept="COMMON"), chunk("B", dept="SLS")
    a.doc = dataclasses.replace(a.doc, security_level="D")
    b.doc = dataclasses.replace(b.doc, security_level="C")
    engine = FakeEngine(result([a, b]), visible={"A", "B"},
                        graph={"A": [conflict("A", "B", "SLS")], "B": [conflict("B", "A", "COMMON")]})
    approvals = []
    allowed = False
    rate_limited = False

    def approve(transfer):
        approvals.append(transfer)
        return allowed and transfer.scope.grades == ("D", "C") and "conflicts" in transfer.scope.fields

    async def handler(request):
        assert "PRIVATE-DOC" not in request.content.decode()
        if rate_limited:
            return httpx.Response(429, json={"error": {"message": SENSITIVE}})
        wrong = [{"text": "못 보는 문서를 인용한 문장", "citations": ["PRIVATE-DOC"]}] if len(seen) == 1 else []  # 첫 답만: 다시 부름
        content = LLMAnswer(status="answered", answer=[{"text": "합성 답변", "citations": [a.chunk_id]}, *wrong])
        return response(provider, content.model_dump_json())

    records_saved(monkeypatch)
    app = create_app(llm_approval=approve)
    client, seen = with_transport(config(provider), handler, app.state.llm_approval)
    app.state.active_pack, app.state.engine, app.state.llm, app.state.pool = "it_service", engine, client, None
    app.state.departments, app.state.qa_departments, app.state.rules = DEPTS, QA_DEPTS, RULES
    app.dependency_overrides[get_auth_context] = lambda: user(dept="SLS")

    args = {"question": "정산", "doc_ids": ["A", "B", "PRIVATE-DOC"]}
    with caplog.at_level(logging.DEBUG):
        blocked = post(app, QA, args)
        assert blocked.status_code == 200 and blocked.json()["result"] == "fallback_excerpts" and not seen
        assert {item["doc_id"] for item in blocked.json()["excerpts"]} == {"A", "B"}
        assert all("security_level" not in item for item in blocked.json()["excerpts"])
        denied_doc = post(app, QA, args | {"doc_ids": ["PRIVATE-DOC"]})
        assert denied_doc.json()["result"] == "insufficient_evidence" and not seen and len(approvals) == 1
        allowed = True
        good = post(app, QA, args)
        assert good.json()["result"] == "answered" and len(seen) == 2 and len(approvals) == 3  # 다시 보낼 때도 전송 승인을 거침
        first, second = (json.loads(request.content)["messages"] for request in seen)  # 공급자마다 실제로 나간 글
        assert second == [*first[:-1], {"role": "user", "content": f"{first[-1]['content']}\n\n{CITATION_RETRY}"}] and approvals[1].scope == approvals[2].scope
        assert good.json()["answer"] == [{"text": "합성 답변", "citations": [a.chunk_id]}]
        assert "security_level" not in good.json()["evidence"][0]
        rate_limited = True
        failed = post(app, QA, args)
        assert failed.status_code == 200 and failed.json()["status"]["reason_codes"] == ["LLM_UNAVAILABLE"]
        assert "retry-after" not in failed.headers and len(seen) == 3
    assert approvals[0].scope.fields == SCOPE.fields | {"conflicts"}
    assert {transfer.scope.purpose for transfer in approvals} == {"qa"}
    assert approvals[-1].scope.trace_id == failed.json()["trace_id"]
    assert SENSITIVE not in caplog.text and MOCK_KEY not in caplog.text
    asyncio.run(client.close())


@pytest.mark.parametrize("provider,change,match", [
    ("unknown", {}, "LLM_PROVIDER"), ("openai", {"llm_api_key": "unused"}, "LLM_API_KEY"),
    ("openai", {"llm_base_url": "https://example.test/v1"}, "official provider"),
    ("openai", {"llm_options_profile": "sampling", "llm_reasoning_effort": "high"}, "OpenAI sampling"),
    ("openai", {"llm_options_profile": "reasoning", "llm_temperature": .2}, "OpenAI reasoning"),
    ("openai", {"llm_model": ""}, "LLM_MODEL"),
    ("anthropic", {"llm_options_profile": "reasoning"}, "unsupported"),
    ("anthropic", {"llm_options_profile": "sampling", "llm_top_p": .8}, "top_p"),
    ("anthropic", {"llm_options_profile": "sampling", "llm_thinking": "adaptive"}, "LLM_THINKING=adaptive"),
    ("anthropic", {"llm_thinking": "enabled"}, "LLM_THINKING"),
    ("openai", {"llm_thinking": "disabled"}, "LLM_THINKING"),
    ("compatible", {"llm_base_url": "http://127.0.0.1:8000/v1", "llm_thinking": "disabled"}, "LLM_THINKING"),
    ("compatible", {"llm_base_url": "https://secret@direct.test/v1"}, "without credentials"),
])
def test_startup_rejects_invalid_configuration(provider, change, match):
    with pytest.raises(ValueError, match=match):
        config(provider, **change)


def test_openai_reasoning_profile_omits_sampling_options():
    from rag_shared.llm_options import request_options

    cfg = config("openai", llm_model="gpt-5.1", llm_options_profile="reasoning", llm_reasoning_effort="low")
    assert request_options(cfg) == {"max_completion_tokens": 4096, "store": False, "reasoning_effort": "low"}


@pytest.mark.parametrize("mode", ["disabled", "adaptive"])
def test_anthropic_thinking_option_is_config_driven(mode):
    from rag_shared.llm_options import request_options

    cfg = config("anthropic", llm_thinking=mode)
    opts = request_options(cfg)
    assert opts == {"max_tokens": 4096, "thinking": {"type": mode}}
    assert "temperature" not in opts

    if mode == "disabled":
        sampling_cfg = config("anthropic", llm_options_profile="sampling", llm_temperature=0.3, llm_thinking=mode)
        assert request_options(sampling_cfg) == {
            "max_tokens": 4096,
            "thinking": {"type": mode},
            "temperature": 0.3,
        }
    else:
        with pytest.raises(ValueError, match="LLM_THINKING=adaptive"):
            config("anthropic", llm_options_profile="sampling", llm_temperature=0.3, llm_thinking=mode)

    async def ok(_request):
        return response("anthropic")

    client, seen = with_transport(cfg, ok)

    async def go():
        assert await client.parse(PROMPT, Out, scope=SCOPE) == Out(answerable=True)
        await client.close()

    asyncio.run(go())
    body = json.loads(seen[0].content)
    assert body["thinking"] == {"type": mode} and "temperature" not in body


def test_anthropic_non_end_turn_preserves_tokens_and_block_types_in_transport_log(caplog):
    cfg = config("anthropic", llm_thinking="adaptive")

    async def truncated_thinking(_request):
        return httpx.Response(200, json={
            "id": "msg_trunc",
            "type": "message",
            "role": "assistant",
            "model": MODELS["anthropic"],
            "content": [{"type": "thinking", "thinking": SENSITIVE, "signature": "sig-fixture"}],
            "stop_reason": "max_tokens",
            "stop_sequence": None,
            "usage": {"input_tokens": 123, "output_tokens": 4096},
        })

    client, seen = with_transport(cfg, truncated_thinking)

    async def go():
        with pytest.raises(LLMFailed) as exc_info:
            await client.parse(PROMPT, Out, scope=SCOPE)
        assert (exc_info.value.code, exc_info.value.detail) == ("LLM_UNAVAILABLE", "response_not_completed")
        await client.close()

    with caplog.at_level(logging.INFO):
        asyncio.run(go())
    assert len(seen) == 1
    assert SENSITIVE not in caplog.text
    safe = [r for r in caplog.records if getattr(r, "event", None) == "qa.llm_transport"]
    assert len(safe) == 1
    msg = safe[0].getMessage()
    assert "status=200" in msg and "input_tokens=123" in msg and "output_tokens=4096" in msg
    assert "block_types=['thinking']" in msg


def test_generation_scoped_wire_logs_are_sanitized(caplog):
    path = "synthetic-path-marker"
    reason = "synthetic-status-marker"
    cfg = config("compatible", llm_base_url=f"https://router.example.test/{path}")

    async def handler(request):
        assert path in str(request.url)
        status = 401 if len(seen) == 1 else 429
        return httpx.Response(status, text=SENSITIVE, extensions={"reason_phrase": reason.encode()})

    client, seen = with_transport(cfg, handler)

    async def go():
        for status in (401, 429):
            with pytest.raises(LLMFailed, match=f"provider_http_{status}"):
                await client.parse(PROMPT, Out, scope=SCOPE)
        await client.close()
        # The filter is local to generation and leaves unrelated HTTPX logging active.
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as other:
            await other.get("https://unrelated.example.test/after")

    with caplog.at_level(logging.DEBUG), caplog.at_level(logging.DEBUG, "httpx"):  # 앱을 띄운 시험이 앞에 있으면 httpx 는 경고부터임(`logs.setup`)
        asyncio.run(go())
    assert len(seen) == 2
    assert all(marker not in caplog.text for marker in (path, reason, SENSITIVE, MOCK_KEY, PROMPT[1]["content"]))
    assert "https://unrelated.example.test/after" in caplog.text
    safe = [r for r in caplog.records if getattr(r, "event", None) == "qa.llm_transport"]
    assert len(safe) == 2 and {r.trace_id for r in safe} == {"qa-fixture"}
    assert "status=401" in safe[0].getMessage() and "status=429" in safe[1].getMessage()


@pytest.mark.parametrize("scenario, sent, reason", [
    ("connect-error", 0, "no_transmissions"),
    ("header-error", 0, "no_transmissions"),
    ("body-error", 1, "no_valid_result"),
    ("401", 1, "no_valid_result"),
    ("429", 1, "no_valid_result"),
    ("200", 1, "validated"),
    ("unapproved", 0, "no_transmissions"),
])
def test_measurement_requires_header_completion_or_provider_response(scenario, sent, reason, monkeypatch):
    from eval_qa import Recording, provider_observations
    from rag_shared import llm_transport

    monkeypatch.setattr(llm_transport, "monotonic", iter((10.0, 20.0, 30.0)).__next__)

    class Stream(httpcore.AsyncNetworkStream):
        written = attempts = 0

        async def write(self, buffer, timeout=None):
            self.attempts += 1
            if scenario == "header-error" or (scenario == "body-error" and self.attempts == 2):
                raise httpcore.WriteError("synthetic zero-byte write failure")
            self.written += len(buffer)

        async def read(self, max_bytes, timeout=None):
            if scenario in ("header-error", "body-error"):
                raise httpcore.ReadError("synthetic peer closed without response")
            status = int(scenario)
            payload = json.dumps(completion('{"status":"insufficient","answer":[]}')).encode() if status == 200 else b"{}"
            header = f"HTTP/1.1 {status} Fixture\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
            return header.encode() + payload

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            return self

        async def aclose(self):
            pass

        def get_extra_info(self, info):
            return None

    stream = Stream()

    class Network(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            assert scenario != "unapproved"
            if scenario == "connect-error":
                raise httpcore.ConnectError("synthetic connection failure")
            return stream

    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool._network_backend = Network()
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: transport)
    recorder = Recording(LLMClient(config("openai"), approve=lambda transfer: scenario != "unapproved"))

    async def go():
        try:
            if scenario == "200":
                assert await recorder.parse(PROMPT, LLMAnswer, scope=SCOPE) == LLMAnswer(status="insufficient", answer=[])
            else:
                with pytest.raises(LLMFailed) as failed:
                    await recorder.parse(PROMPT, LLMAnswer, scope=SCOPE)
                if scenario in ("401", "429"):
                    assert failed.value.detail == f"provider_http_{scenario}"
        finally:
            await recorder.llm.close()

    asyncio.run(go())
    validation, latencies, blocked = provider_observations([{"kind": "main", "llm": recorder.last}])
    assert (validation["sent"], validation["reason"], len(latencies)) == (sent, reason, sent)
    assert latencies == ([10.0] if sent else [])
    assert blocked == int(scenario == "unapproved")
    assert (stream.written > 0) == bool(sent)
    if scenario == "header-error":
        assert (stream.attempts, stream.written) == (1, 0)


@pytest.mark.parametrize("responds", [False, True])
def test_mock_transport_confirmation_uses_response_without_header_events(responds, monkeypatch):
    from rag_shared import llm_transport

    monkeypatch.setattr(llm_transport, "monotonic", iter((10.0, 30.0)).__next__)

    async def handler(request):
        if not responds:
            raise httpx.WriteError("synthetic write failure without wire events")
        return response("openai")

    client, seen = with_transport(config("openai"), handler)
    observation = llm_transport.Transmission()

    async def go():
        try:
            if responds:
                assert await client.parse(PROMPT, Out, scope=SCOPE, transmission=observation) == Out(answerable=True)
            else:
                with pytest.raises(LLMFailed):
                    await client.parse(PROMPT, Out, scope=SCOPE, transmission=observation)
        finally:
            await client.close()

    asyncio.run(go())
    assert len(seen) == 1
    assert observation.latency_s == (20.0 if responds else None)
    assert observation.status_code == (200 if responds else None)


def test_parse_per_request_overrides_respect_provider_options():
    from rag_api.qa.rewrite import RewriteOutput
    from rag_shared.llm_policy import REWRITE_FIELDS

    rewrite_json = RewriteOutput(standalone_query="법인카드 한도", is_followup=True).model_dump_json()

    async def ok_for(provider):
        async def handler(_request):
            return response(provider, rewrite_json)
        return handler

    async def run():
        # 1) OpenAI reasoning profile: max_completion_tokens 전용 + disable_thinking 시 reasoning_effort 제거
        o_cfg = config("openai", llm_model="gpt-5.1", llm_options_profile="reasoning", llm_reasoning_effort="low")
        o_client, o_seen = with_transport(o_cfg, await ok_for("openai"))
        o_scope = InputScope("qa_rewrite", "t1", "it_service", ("B",), REWRITE_FIELDS)
        out = await o_client.parse(PROMPT, RewriteOutput, scope=o_scope, timeout_s=1.5, max_tokens=128, disable_thinking=True)
        assert out == RewriteOutput(standalone_query="법인카드 한도", is_followup=True)
        o_body = json.loads(o_seen[0].content)
        assert o_body["max_completion_tokens"] == 128 and "max_tokens" not in o_body and "reasoning_effort" not in o_body
        await o_client.close()

        # 2) Anthropic adaptive thinking: max_tokens=128 + thinking={"type": "disabled"} 덮어쓰기
        a_cfg = config("anthropic", llm_thinking="adaptive")
        a_client, a_seen = with_transport(a_cfg, await ok_for("anthropic"))
        await a_client.parse(PROMPT, RewriteOutput, scope=o_scope, timeout_s=1.5, max_tokens=128, disable_thinking=True)
        a_body = json.loads(a_seen[0].content)
        assert a_body["max_tokens"] == 128 and a_body["thinking"] == {"type": "disabled"}
        await a_client.close()

        # 3) Anthropic thinking 미설정 모델: disable_thinking=True 여도 thinking 키를 새로 넣지 않음
        a_plain_cfg = config("anthropic", llm_thinking="")
        a_plain, a_plain_seen = with_transport(a_plain_cfg, await ok_for("anthropic"))
        await a_plain.parse(PROMPT, RewriteOutput, scope=o_scope, timeout_s=1.5, max_tokens=128, disable_thinking=True)
        a_plain_body = json.loads(a_plain_seen[0].content)
        assert a_plain_body["max_tokens"] == 128 and "thinking" not in a_plain_body
        await a_plain.close()

        # 4) qa_rewrite 에서 history 빠진 scope 는 _authorize 거부
        bad_scope = InputScope("qa_rewrite", "t1", "it_service", ("B",), frozenset({"question"}))
        c_bad, c_seen = with_transport(config("openai"), await ok_for("openai"))
        with pytest.raises(LLMFailed, match="egress_not_approved"):
            await c_bad.parse(PROMPT, RewriteOutput, scope=bad_scope)
        assert c_seen == []
        await c_bad.close()

    asyncio.run(run())
