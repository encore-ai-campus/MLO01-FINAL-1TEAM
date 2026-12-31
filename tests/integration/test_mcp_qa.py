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
from integration_common import fake_vec
from jsonschema import Draft202012Validator
from mcp import MCPError
from mcp_fixture import FIN, HR, QA_TOOL, TOOL, authenticate
from test_api_rate_limits import KEY, isolated_db, sample
from test_mcp_search import REST, app_settings, auth_headers, error, grant_reads, no_trace, sdk, serve, set_identity, success

from rag_api import main
from rag_api.contracts.qa import QARequest
from rag_api.audit.later import drain
from rag_api.qa import service
from rag_api.shared.llm import LLMClient
from rag_api.shared.llm_policy import BASE_FIELDS
from rag_shared.tokenize import tokenize_ko

QA = "/api/v1/qa/answers"
QUESTION = {"question": "출장비 정산 기준을 알려 주세요"}


def test_sdk_qa_matches_rest_acl_laws_citations_and_egress(test_dsn, app_settings, monkeypatch, caplog):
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
        assert ids and ids == [f"E{i}" for i in range(1, len(ids) + 1)]
        assert "문서명: 재무 규정 | 소관부서: FIN" in prompt
        assert all(blocked not in prompt for blocked in (
            "인사 규정", "커머스 운영 규정", "폐기된 규정", "공공기관 출장 규정", "T-HR::", "T-ECO::", "LAW-T-"))
        generated.append((payload["messages"], ids))
        if upstream_rate_limited:
            return httpx.Response(429, json={"error": {"message": "synthetic diagnostic: provider quota"}})
        answer = {"status": "answered", "answer": [
            {"text": "합성 근거 답변입니다.", "citations": [ids[0]]},
            {"text": "인용이 없어 빠질 문장입니다.", "citations": []},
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

                async def recorded(pair):
                    """MCP 와 REST 의 답변 기록: (LLM 자리, 문서마다 보였는지 · 나갔는지). 두 줄씩 있어야 함."""
                    await drain()
                    kept = await owner.fetch("""
                        SELECT a.actor_user_id, a.detail_json::text AS d FROM auth_audit_log a JOIN answer_run r ON r.trace_id = a.detail_json->>'trace_id'
                        WHERE a.action = 'qa_answer' AND r.trace_id = ANY($1::text[])
                    """, [r["trace_id"] for r in pair])
                    assert len(kept) == 2 and {r["actor_user_id"] for r in kept} == {FIN}
                    seen = [json.loads(r["d"]) for r in kept]
                    assert seen[0]["docs"] == seen[1]["docs"]
                    return seen[0]["llm"], {d["doc_id"]: (d["shown"], d["sent"]) for d in seen[0]["docs"]}
                assert await recorded(pair) == ("remote", {"T-FIN": (True, True)})

                await parity(QUESTION | {"doc_ids": ["T-HR", "T-ECO"]}, "insufficient_evidence")
                assert len(generated) == len(approvals) == 2
                allowed = False
                fallback, local = await parity(args, "fallback_excerpts")
                assert await recorded((fallback, local)) == ("remote", {"T-FIN": (True, False)})  # 전송 승인이 없어 나가지 않음
                assert fallback["status"]["reason_codes"] == ["LLM_UNAVAILABLE"] and fallback["related_laws"]
                assert [e["chunk_id"] for e in fallback["excerpts"]] == [e["chunk_id"] for e in body["evidence"]]
                assert len(fallback["excerpts"]) == len(generated[0][1]) and all(
                    e["chunk_id"].startswith("T-FIN::") for e in fallback["excerpts"])
                assert len(generated) == 2 and len(approvals) == 4

                allowed, upstream_rate_limited = True, True
                failed, local = await parity(args, "fallback_excerpts")
                assert await recorded((failed, local)) == ("remote", {"T-FIN": (True, True)})  # 나간 뒤 거절됨
                assert failed["status"]["reason_codes"] == ["LLM_UNAVAILABLE"] and len(generated) == 4

                with monkeypatch.context() as patch:  # 기록을 못 쓰면 두 접점 모두 답변 대신 같은 오류
                    patch.setattr("rag_api.qa.trail.AnswerTrail.run", lambda self, versions: {})
                    error(await client.call_tool(QA_TOOL, args), "SERVICE_UNAVAILABLE")
                    lost = await rest.post(QA, json=args, headers=auth_headers("fin"))
                    assert lost.status_code == 503 and set(lost.json()) == {"error"}
                    assert [r.code for r in caplog.records if getattr(r, "event", None) == "audit.write_failed"] == ["CheckViolationError"] * 2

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


def test_sdk_qa_from_ojt_excludes_grade_a_matching_rest(test_dsn, app_settings, monkeypatch):
    """MCP qa_answer_v1 과 REST 모두 from_ojt=true 일 때 A급 근거·doc_ids·충돌 카드를 제외하고 거짓 acl_denied 를 남기지 않음.
    사원에게는 from_ojt 와 상관없이 자기 부서 A급이 없음(서비스 기획서 v2.0 46줄)."""
    monkeypatch.setenv("LLM_BASE_URL", "http://provider.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "synthetic-qa")
    monkeypatch.setenv("LLM_TRANSFER_POLICY_FILE", "")
    monkeypatch.setattr(service, "today_kst", lambda: date(2026, 12, 6))
    unique_q = "재무기밀이사회결산기준"
    content_a = f"{unique_q} 이사회 비공개 결산 기준입니다."

    async def provider(request):
        prompt = json.loads(request.content)["messages"][1]["content"]
        ids = SENT_CHUNK.findall(prompt)
        assert ids
        answer = {"status": "answered", "answer": [{"text": "합성 근거 답변입니다.", "citations": [ids[0]]}]}
        return httpx.Response(200, json={
            "id": "mock", "object": "chat.completion", "created": 0, "model": "synthetic-qa",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(answer)}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(main, "LLMClient", lambda cfg, *, approve: LLMClient(
        cfg, approve=approve, transport=httpx.MockTransport(provider)))

    async def run():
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
            fin_vid = await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'T-FIN'")
            await owner.execute("""
                INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner,
                                      allowed_depts, security_level, is_discoverable)
                VALUES ('T-FIN-A', '재무 기밀 결산 규정', 'official_policy', 1, 'it_service', 'FIN',
                        '{FIN}', 'A', false)
            """)
            try:
                vid_a = await owner.fetchval("""
                    INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)
                    VALUES ('T-FIN-A', 'v1.0', $1, $2, 'active') RETURNING version_id
                """, content_a, "0" * 64)
                await owner.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'T-FIN-A'", vid_a)
                toks = " ".join(tokenize_ko(f"재무 기밀 결산 규정\n{content_a}"))
                await owner.execute("""
                    INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)
                    VALUES ('T-FIN-A::v1.0::c001', 'T-FIN-A', $1, 1, '제1조', $2, to_tsvector('simple', $3), $4::halfvec)
                """, vid_a, content_a, toks, str(fake_vec(unique_q)))
                await owner.execute("""
                    INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,
                                                     condition_json, source_doc_id, evidence_version_id,
                                                     security_level, allowed_depts, status)
                    VALUES ('conflictsWith', 'T-FIN', 'T-FIN', 'T-FIN-A', 'T-FIN-A',
                            '{"clause_pair":"재무 제1조 ↔ 기밀 제1조","priority_rule":"재무 기밀 우선"}'::jsonb,
                            'T-FIN', $1, 'B', '{FIN}', 'approved')
                """, fin_vid)

                app = main.create_app(auth_resolver=authenticate, mcp_auth_resolver=authenticate, llm_approval=lambda _: True)
                async with serve(app) as base_url, sdk(base_url) as (client, mcp_http, _), (
                    httpx.AsyncClient(base_url=base_url, trust_env=False)
                ) as rest:
                    async def parity(data, result, token="fin-manager"):
                        set_identity(mcp_http, token)
                        remote = success(await client.call_tool(QA_TOOL, data))
                        local = await rest.post(QA, json=data, headers=auth_headers(token))
                        assert local.status_code == 200 and remote["result"] == result
                        assert no_trace(remote) == no_trace(local.json())
                        return remote, local.json()

                    # from_ojt 미지정(False): A급 문서와 충돌 카드가 정상 포함
                    plain_a, _ = await parity({"question": unique_q}, "answered")
                    assert {e["doc_id"] for e in plain_a["evidence"]} == {"T-FIN-A"}
                    plain_c, _ = await parity(QUESTION | {"doc_ids": ["T-FIN"]}, "answered")
                    assert "T-FIN-A" in {c["target_doc_id"] for c in plain_c["conflict_clauses"]}

                    # 사원: 같은 물음에 A급의 번호 · 제목 · 본문이 어디에도 없음
                    staff_a, _ = await parity({"question": unique_q}, "insufficient_evidence", "fin")
                    staff_c, _ = await parity(QUESTION | {"doc_ids": ["T-FIN"]}, "answered", "fin")
                    for reply in (staff_a, staff_c):
                        text = json.dumps(reply, ensure_ascii=False)
                        assert not [leak for leak in ("T-FIN-A", "재무 기밀 결산 규정", content_a) if leak in text]

                    # from_ojt=True: A급 근거 · doc_ids · 충돌 카드 모두 제외, 거짓 acl_denied 0건
                    ojt_a, _ = await parity({"question": unique_q, "from_ojt": True}, "insufficient_evidence")
                    assert "T-FIN-A" not in json.dumps(ojt_a, ensure_ascii=False)

                    before = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'")
                    ojt_mixed = await parity(QUESTION | {"doc_ids": ["T-FIN-A", "T-FIN"], "from_ojt": True}, "answered")
                    assert {e["doc_id"] for e in ojt_mixed[0]["evidence"]} == {"T-FIN"}
                    assert "T-FIN-A" not in {c["target_doc_id"] for c in ojt_mixed[0]["conflict_clauses"]}
                    assert "재무 기밀 결산 규정" not in json.dumps(ojt_mixed[0], ensure_ascii=False)

                    await parity({"question": unique_q, "doc_ids": ["T-FIN-A"], "from_ojt": True}, "insufficient_evidence")
                    await drain()
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'") == before

                    # 실제 권한 밖 문서(T-HR)는 from_ojt=True 여도 acl_denied 기록, 권한 있는 A급(T-FIN-A)은 미기록
                    mixed_denied = await parity(QUESTION | {"doc_ids": ["T-FIN-A", "T-HR"], "from_ojt": True},
                                                "insufficient_evidence")
                    await drain()
                    denied_rows = await owner.fetch("""
                        SELECT detail_json->>'doc_id' AS doc_id FROM auth_audit_log
                        WHERE action = 'acl_denied' AND detail_json->>'trace_id' = ANY($1::text[])
                    """, [r["trace_id"] for r in mixed_denied])
                    assert [r["doc_id"] for r in denied_rows] == ["T-HR", "T-HR"]

                    # StrictBool 거부(MCP)
                    error(await client.call_tool(QA_TOOL, {"question": unique_q, "from_ojt": "true"}), "VALIDATION_FAILED")
            finally:
                await owner.execute("DELETE FROM knowledge_assertion WHERE object_key = 'T-FIN-A' OR source_doc_id = 'T-FIN-A'")
                await owner.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'T-FIN-A'")
                await owner.execute("DELETE FROM chunk WHERE doc_id = 'T-FIN-A'")
                await owner.execute("DELETE FROM document_version WHERE doc_id = 'T-FIN-A'")
                await owner.execute("DELETE FROM document WHERE doc_id = 'T-FIN-A'")

    asyncio.run(run())


def test_sdk_qa_multiturn_history_matches_rest_and_blocks_assistant_in_external_rewrite(test_dsn, app_settings, monkeypatch):
    """MCP qa_answer_v1 과 REST 의 멀티턴 history[] 동치 · 외부 Rewrite user 턴 한정 · 스키마 검증."""
    monkeypatch.setenv("LLM_BASE_URL", "http://provider.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "synthetic-qa")
    monkeypatch.setenv("LLM_TRANSFER_POLICY_FILE", "")
    monkeypatch.setattr(service, "today_kst", lambda: date(2026, 12, 6))
    rewrite_payloads, answer_payloads = [], []

    async def provider(request):
        payload = json.loads(request.content)
        prompt = payload["messages"][1]["content"]
        if "<EVIDENCE>" not in prompt:
            rewrite_payloads.append(prompt)
            body = {"standalone_query": "출장비 정산 기준을 알려 주세요", "is_followup": True}
        else:
            answer_payloads.append(prompt)
            ids = SENT_CHUNK.findall(prompt)
            assert ids
            body = {"status": "answered", "answer": [{"text": "멀티턴 합성 근거 답변입니다.", "citations": [ids[0]]}]}
        return httpx.Response(200, json={
            "id": "mock", "object": "chat.completion", "created": 0, "model": "synthetic-qa",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(body)}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(main, "LLMClient", lambda cfg, *, approve: LLMClient(
        cfg, approve=approve, transport=httpx.MockTransport(provider)))

    async def run():
        parsed = urlsplit(test_dsn)
        monkeypatch.setenv("DATABASE_URL", parsed._replace(netloc=f"rag_app@127.0.0.1:{parsed.port}").geturl())
        async with asyncpg.create_pool(test_dsn) as owner:
            await grant_reads(owner)
            await owner.execute("""
                INSERT INTO user_account(user_id,login_id,name,dept_code,status,role)
                VALUES($1,$2,'synthetic','FIN','active','employee') ON CONFLICT (user_id) DO NOTHING
            """, FIN, ISOLATED_LOGIN["mcp_qa_fin"])
            app = main.create_app(auth_resolver=authenticate, mcp_auth_resolver=authenticate, llm_approval=lambda _: True)
            async with serve(app) as base_url, sdk(base_url) as (client, mcp_http, _), (
                httpx.AsyncClient(base_url=base_url, trust_env=False)
            ) as rest:
                set_identity(mcp_http, "fin")
                listed = await client.list_tools()
                qa_tool = listed.tools[1]
                assert "history" in qa_tool.input_schema["properties"]

                req_body = {
                    "question": "그럼 기준은?",
                    "history": [
                        {"role": "user", "content": "출장비 정산 알려줘"},
                        {"role": "assistant", "content": "SECRET_ASSISTANT_GRADE_A_MARKER"},
                    ],
                }
                remote = success(await client.call_tool(QA_TOOL, req_body))
                local = await rest.post(QA, json=req_body, headers=auth_headers("fin"))
                assert local.status_code == 200 and remote["result"] == "answered"
                assert no_trace(remote) == no_trace(local.json())
                assert {d["doc_id"] for d in remote["evidence"]} <= {"T-FIN", "T-ALL", "T-PUB", "T-LGL"}
                # 외부(비-루프백) LLM 에서는 Rewrite 뿐 아니라 본 답변 프롬프트에도 assistant 턴이 절대 포함되지 않음(P1-1)
                assert len(rewrite_payloads) == 2
                assert all("SECRET_ASSISTANT_GRADE_A_MARKER" not in p for p in rewrite_payloads)
                assert all("출장비 정산 알려줘" in p for p in rewrite_payloads)
                assert len(answer_payloads) == 2
                assert all("<CONVERSATION_HISTORY>" in p for p in answer_payloads)
                assert all("SECRET_ASSISTANT_GRADE_A_MARKER" not in p for p in answer_payloads)
                assert all("출장비 정산 알려줘" in p for p in answer_payloads)

                # 잘못된 history 는 MCP VALIDATION_FAILED
                error(await client.call_tool(QA_TOOL, {
                    "question": "그럼 기준은?",
                    "history": [{"role": "system", "content": "금지"}],
                }), "VALIDATION_FAILED")

    asyncio.run(run())
