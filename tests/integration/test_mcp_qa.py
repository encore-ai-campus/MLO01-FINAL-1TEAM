"""QA MCP and REST parity using official SDK HTTP and disposable v2.3 PostgreSQL."""
import asyncio
from datetime import date
import hashlib
import hmac
import json
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
import yaml

pytest.importorskip("mcp")

from fakes import SENT_CHUNK
from integration_accounts import ISOLATED_LOGIN
from jsonschema import Draft202012Validator
from mcp import MCPError
from mcp_fixture import FIN, HR, QA_TOOL, TOOL, authenticate
from test_api_rate_limits import KEY, isolated_db, sample
from test_mcp_search import REST, app_settings, auth_headers, error, grant_reads, no_trace, sdk, serve, set_identity, success

from rag_api import main
from rag_api.contracts.qa import QARequest
from rag_api.documents.service import drain
from rag_api.qa import service
from rag_api.shared.llm import LLMClient
from rag_api.shared.llm_policy import BASE_FIELDS

QA = "/api/v1/qa/answers"
QUESTION = {"question": "출장비 정산 기준을 알려 주세요"}


def test_sdk_qa_matches_rest_acl_laws_citations_and_egress(test_dsn, app_settings, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://provider.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "synthetic-qa")
    monkeypatch.setenv("LLM_TRANSFER_POLICY_FILE", "")
    monkeypatch.setattr(service, "today_kst", lambda: date(2026, 12, 6))
    approvals, generated = [], []
    allowed, upstream_rate_limited = True, False

    def approve(transfer):
        approvals.append(transfer)
        return allowed

    async def provider(request):
        assert str(request.url) == "http://provider.invalid/v1/chat/completions"
        payload = json.loads(request.content)
        prompt = payload["messages"][1]["content"]
        ids = SENT_CHUNK.findall(prompt)
        assert ids and all(cid.startswith("T-FIN::") for cid in ids)
        assert "T-HR::" not in prompt and "T-ECO::" not in prompt and "LAW-T-" not in prompt
        generated.append((payload["messages"], ids))
        if upstream_rate_limited:
            return httpx.Response(429, json={"error": {"message": "synthetic diagnostic: provider quota"}})
        answer = {"status": "answered", "answer": [
            {"text": "합성 근거 답변입니다.", "citations": [ids[0]]},
            {"text": "제외될 인용입니다.", "citations": ["T-HR::v1::c001"]},
        ]}
        return httpx.Response(200, json={
            "id": "mock", "object": "chat.completion", "created": 0, "model": "synthetic-qa",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(answer)}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(main, "LLMClient", lambda cfg, *, approve: LLMClient(
        cfg, approve=approve, transport=httpx.MockTransport(provider)))

    async def run():
        nonlocal allowed, upstream_rate_limited
        parsed = urlsplit(test_dsn)
        monkeypatch.setenv("DATABASE_URL", parsed._replace(netloc=f"rag_app@127.0.0.1:{parsed.port}").geturl())
        async with asyncpg.create_pool(test_dsn) as owner:
            await grant_reads(owner)
            await owner.execute("""
                GRANT INSERT (action,actor_user_id,target_user_id,detail_json,ip_address),
                      SELECT (log_id) ON auth_audit_log TO rag_app;
            """)
            await owner.execute("""
                INSERT INTO user_account(user_id,login_id,name,dept_code,status,role)
                VALUES($1,$2,'synthetic','FIN','active','employee') ON CONFLICT (user_id) DO NOTHING
            """, FIN, ISOLATED_LOGIN["mcp_qa_fin"])
            app = main.create_app(auth_resolver=authenticate, mcp_auth_resolver=authenticate, llm_approval=approve)
            async with serve(app) as base_url, sdk(base_url) as (client, mcp_http, _), (
                httpx.AsyncClient(base_url=base_url, trust_env=False)
            ) as rest:
                assert tuple(await app.state.pool.fetchrow("SELECT session_user,current_user")) == ("rag_app", "rag_app")
                set_identity(mcp_http, "fin")
                listed = await client.list_tools()
                tool = listed.tools[1]
                assert tool.name == QA_TOOL and tool.input_schema == QARequest.model_json_schema()
                schema = tool.output_schema
                Draft202012Validator.check_schema(schema)
                assert schema["type"] == "object" and schema["discriminator"]["propertyName"] == "result"
                assert set(schema["discriminator"]["mapping"]) == {"answered", "insufficient_evidence", "fallback_excerpts"}
                assert {r["$ref"] for r in schema["oneOf"]} == set(schema["discriminator"]["mapping"].values())
                assert all(ref.removeprefix("#/$defs/") in schema["$defs"] for ref in schema["discriminator"]["mapping"].values())

                async def parity(data, result):
                    remote = success(await client.call_tool(QA_TOOL, data))
                    local = await rest.post(QA, json=data, headers=auth_headers("fin"))
                    assert local.status_code == 200 and remote["result"] == result
                    assert no_trace(remote) == no_trace(local.json())
                    Draft202012Validator(schema).validate(remote)
                    return remote, local.json()

                args = QUESTION | {"doc_ids": ["T-HR", "T-FIN", "T-ECO", "T-RETIRED", "T-BENCH", "MISSING"]}
                pair = await parity(args, "answered")
                body = pair[0]
                assert body["related_laws"] and {d["doc_id"] for d in body["evidence"]} == {"T-FIN"}
                assert body["answer"] == [{"text": "합성 근거 답변입니다.", "citations": [body["evidence"][0]["chunk_id"]]}]
                assert len(generated) == len(approvals) == 2 and generated[0] == generated[1]
                assert [transfer.scope.trace_id for transfer in approvals] == [r["trace_id"] for r in pair]
                assert all(transfer.scope.pack == "it_service" and transfer.scope.purpose == "qa"
                           and BASE_FIELDS <= transfer.scope.fields for transfer in approvals)
                await drain()  # 거부 감사는 응답 뒤에 써짐
                views = await owner.fetch("""
                    SELECT actor_user_id, ip_address, detail_json->>'doc_id' AS denied_doc, detail_json->>'trace_id' AS trace
                    FROM auth_audit_log WHERE action='acl_denied' AND detail_json->>'trace_id'=ANY($1::text[])
                """, [r["trace_id"] for r in pair])
                assert len(views) == 2 and all((r["actor_user_id"], r["ip_address"], r["denied_doc"]) == (FIN, "127.0.0.1", "T-HR")
                                                for r in views)

                await parity(QUESTION | {"doc_ids": ["T-HR", "T-ECO"]}, "insufficient_evidence")
                assert len(generated) == len(approvals) == 2
                allowed = False
                fallback, _ = await parity(args, "fallback_excerpts")
                assert fallback["status"]["reason_codes"] == ["LLM_UNAVAILABLE"] and fallback["related_laws"]
                assert [e["chunk_id"] for e in fallback["excerpts"]] == generated[0][1]
                assert len(generated) == 2 and len(approvals) == 4

                allowed, upstream_rate_limited = True, True
                failed, _ = await parity(args, "fallback_excerpts")
                assert failed["status"]["reason_codes"] == ["LLM_UNAVAILABLE"] and len(generated) == 4

                with monkeypatch.context() as patch:
                    patch.setattr(service, "answer", AsyncMock(side_effect=asyncpg.PostgresConnectionError("synthetic diagnostic")))
                    error(await client.call_tool(QA_TOOL, QUESTION), "SERVICE_UNAVAILABLE")
                    assert (await rest.post(QA, json=QUESTION, headers=auth_headers("fin"))).status_code == 503

    asyncio.run(run())


def test_qa_sdk_and_rest_share_one_charge_per_call_and_keep_search_independent(app_settings, monkeypatch, tmp_path):
    policy_file = tmp_path / "qa-limits.yaml"
    policy_file.write_text(yaml.safe_dump(sample(burst=2, day=3, minute_seconds=3600).model_dump(mode="json")))
    monkeypatch.setenv("RAG_API_LIMITS_FILE", str(policy_file))
    monkeypatch.setenv("RAG_RATE_LIMIT_KEY", KEY.hex())
    answer = AsyncMock(wraps=service.answer)
    monkeypatch.setattr(service, "answer", answer)

    async def run():
        async with isolated_db() as db:
            await grant_reads(db.owner)
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_app"))
            app = main.create_app(auth_resolver=authenticate, mcp_auth_resolver=authenticate)
            async with serve(app) as base_url, sdk(base_url) as (client, mcp_http, wire_log), (
                httpx.AsyncClient(base_url=base_url, trust_env=False)
            ) as rest:
                async def web(token="fin"):
                    return await rest.post(QA, json=QUESTION, headers=auth_headers(token))

                async def mcp_call(token="fin", arguments=QUESTION):
                    set_identity(mcp_http, token)
                    return await client.call_tool(QA_TOOL, arguments)

                for token, code in ((None, "UNAUTHENTICATED"), ("pending", "ACCOUNT_PENDING"),
                                    ("revision", "ACCOUNT_PENDING"), ("rejected", "ACCOUNT_REJECTED"),
                                    ("fin", "VALIDATION_FAILED")):
                    error(await mcp_call(token, {"question": []}), code)
                for token, status in (("expired", 401), ("inactive", 403)):
                    with pytest.raises(MCPError):
                        await mcp_call(token, {"question": []})
                    assert wire_log[-1][1] == status
                assert not answer.await_count and await db.owner.fetchval("SELECT count(*) FROM api_rate.counter") == 0

                assert success(await mcp_call())["result"] == "insufficient_evidence"
                assert (await web()).status_code == 200
                minute = error(await mcp_call(), "RATE_LIMITED")["retry_after"]
                blocked = await web()
                assert blocked.status_code == 429 and abs(int(blocked.headers["Retry-After"]) - minute) <= 1
                assert answer.await_count == 2
                key = hmac.digest(KEY, f"user:{FIN}".encode(), "sha256").hex()
                await db.owner.execute("UPDATE api_rate.counter SET state=jsonb_set(state,'{usage,qa,minute,0}','0')"
                                       " WHERE subject_key=$1", key)
                assert (await web()).status_code == 200
                daily = error(await mcp_call(), "RATE_LIMITED")["retry_after"]
                state = json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter WHERE subject_key=$1", key))
                assert state["usage"]["qa"]["minute"][1] == 1 and state["usage"]["qa"]["day"][1] == 3
                now = await db.owner.fetchval("SELECT extract(epoch FROM clock_timestamp())::float8")
                assert abs(daily - (state["usage"]["qa"]["day"][0] - now)) <= 2 and answer.await_count == 3

                assert (await rest.post(REST, json={"query": "정산"}, headers=auth_headers("fin"))).status_code == 200
                success(await client.call_tool(TOOL, {"query": "정산"}))
                search_state = json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter WHERE subject_key=$1", key))
                assert search_state["usage"]["qa"] == state["usage"]["qa"] and search_state["usage"]["search"]["day"][1] == 2

                assert (await web("hr")).status_code == 200
                rest_r, mcp_r = await asyncio.gather(web("hr"), mcp_call("hr"))
                assert (rest_r.status_code == 429) != mcp_r.is_error and answer.await_count == 5
                hr_key = hmac.digest(KEY, f"user:{HR}".encode(), "sha256").hex()
                hr_state = json.loads(await db.owner.fetchval("SELECT state FROM api_rate.counter WHERE subject_key=$1", hr_key))
                assert hr_state["usage"]["qa"]["minute"][1] == hr_state["usage"]["qa"]["day"][1] == 2

                await db.owner.execute("DELETE FROM api_rate.policy")
                error(await mcp_call(), "SERVICE_UNAVAILABLE")
                assert (await web()).status_code == 503 and answer.await_count == 5
            app_settings[1].assert_not_called()

    asyncio.run(run())
