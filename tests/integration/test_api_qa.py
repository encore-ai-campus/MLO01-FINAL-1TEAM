"""AI 답변을 HTTP 로(qa 계획 4.2). 시드 계정을 요청자로 넣어(requester.py) 질문. 앱은 conftest 의 `api`(가짜 임베더·가짜 LLM)로 띄움.
볼 수 있는 문서는 test_retrieve 의 표."""
import json
import socket

import pytest
from integration_accounts import LOGIN
from integration_common import CURRENT_LAWS, fake_vec
from fakes import FakeLLM
from requester import headers
from test_api_search import REQUESTERS, _requester  # noqa: F401  (autouse 고정물)
from test_retrieve import ALL_EMP

from rag_api.audit.later import drain
from rag_api.qa.evidence import Judged
from rag_api.shared.llm import LLMClient
from rag_shared.tokenize import tokenize_ko

QUESTION = "출장비 정산 기준을 알려 주세요"


async def ask(client, email, **body):
    return await client.post("/api/v1/qa/answers", json={"question": QUESTION, **body}, headers=headers(email))


@pytest.mark.parametrize("email, status, code", [
    (None, 401, "UNAUTHENTICATED"), (LOGIN["pending"], 403, "ACCOUNT_PENDING"),
    (LOGIN["revision"], 403, "ACCOUNT_PENDING"), (LOGIN["rejected"], 403, "ACCOUNT_REJECTED")])
def test_only_active_accounts(api, email, status, code):
    async def run(client, conn):
        for body in ({}, {"question": ""}):  # 본문이 틀려도 계정 확인이 먼저
            r = await ask(client, email, **body)
            assert (r.status_code, r.json()["error"]["code"]) == (status, code)
    api(run)


def test_answered_within_acl_per_requester(api):
    async def run(client, conn):
        for who in ("hr", "fin", "pln_sls", "admin"):
            email, visible = REQUESTERS[who]
            r = await ask(client, email)
            body = r.json()
            assert r.status_code == 200 and body["result"] == "answered", who
            assert body["status"] == {"complete": True, "is_fallback": False, "reason_codes": []}, who
            docs = {e["doc_id"] for e in body["evidence"]}
            assert docs and docs <= visible, who  # 근거에 볼 수 없는 문서 0건
            assert all(e["chunk_id"].split("::")[0] == e["doc_id"] for e in body["evidence"]), who
            assert {c for s in body["answer"] for c in s["citations"]} == {e["chunk_id"] for e in body["evidence"]}, who
            assert body["trace_id"].startswith("qa-")
    api(run)


def test_no_llm_address_is_stage1_fallback(api, monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL")
    monkeypatch.delenv("LLM_MODEL")

    async def run(client, conn):
        body = (await ask(client, LOGIN["fin"])).json()
        assert body["result"] == "fallback_excerpts"
        assert body["status"] == {"complete": True, "is_fallback": True, "reason_codes": ["LLM_UNAVAILABLE"]}
        assert {e["doc_id"] for e in body["excerpts"]} <= REQUESTERS["fin"][1]
    api(run)


def test_llm_timeout_is_200_fallback_not_503(api, monkeypatch):
    """실제 LLM 클라이언트로, 연결은 받고 응답하지 않는 소켓에 보냄. TimeoutError(OSError 하위)가 main 의 503 으로 새지 않음."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{s.getsockname()[1]}/v1")
        monkeypatch.setenv("LLM_TIMEOUT_S", "0.3")
        monkeypatch.setenv("QA_REWRITE_TIMEOUT_S", "0.3")

        async def run(client, conn):
            r = await ask(client, LOGIN["fin"])
            assert r.status_code == 200 and r.json()["result"] == "fallback_excerpts"
            assert r.json()["status"] == {"complete": True, "is_fallback": True, "reason_codes": ["LLM_TIMEOUT"]}
        api(run, llm=LLMClient)


def test_insufficient_evidence_with_ojt_questions(api):
    async def run(client, conn):
        body = (await ask(client, LOGIN["fin"], question="회사 근처 점심 맛집 추천해 줘")).json()
        ojt = json.loads(await conn.fetchval("SELECT ojt_questions_json::text FROM department WHERE dept_code = 'FIN'"))
        assert body["result"] == "insufficient_evidence" and body["message"] == "질문하신 내용과 일치하는 사내 규정 근거를 찾지 못했습니다."
        assert body["suggested_questions"] == ojt and ojt  # 요청자 주 부서(FIN)의 OJT 추천 질문
        assert body["status"]["is_fallback"] is False
    api(run)


def test_doc_ids_narrow_to_visible_selected_docs(api):
    async def run(client, conn):
        uid = await conn.fetchval(f"SELECT user_id FROM user_account WHERE login_id = '{LOGIN['fin']}'")
        before = await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'")
        body = (await ask(client, LOGIN["fin"], doc_ids=["T-HR", "T-FIN", "없는-문서", "T-LGL-ECO", "T-LGL-OLD", "T-LGL-BAD",
                                                              "T-ECO", "T-BADPTR", "T-BENCH"])).json()
        assert body["result"] == "answered" and {e["doc_id"] for e in body["evidence"]} == {"T-FIN"}
        # 뺀 문서 중 현행·활성 팩인데 볼 수 없는 T-HR 만 감사 로그 ACL_DENIED 한 줄. 없는 ID·다른 팩(T-LGL-ECO 는 부서로도 못 봄)·
        # 현행 포인터 없음(T-LGL-OLD)·포인터가 폐기 버전(T-LGL-BAD)·벤치마크는 남기지 않음(거짓 기록). 응답에는 알리지 않음
        await drain()  # 거부 감사는 응답 뒤에 써짐
        rows = await conn.fetch("SELECT actor_user_id, target_user_id, detail_json::text AS d, ip_address FROM auth_audit_log"
                                " WHERE action = 'acl_denied' ORDER BY created_at")
        assert len(rows) == before + 1 and rows[-1]["actor_user_id"] == uid and rows[-1]["target_user_id"] is None
        role = await conn.fetchval(f"SELECT lower(role) FROM user_account WHERE login_id = '{LOGIN['fin']}'")
        assert json.loads(rows[-1]["d"]) == {"doc_id": "T-HR", "trace_id": body["trace_id"], "actor_role": role,  # 원문 보기 거부와 같은 모양
                                             "reason": "dept_forbidden", "via": "qa_doc_ids"}
        assert rows[-1]["ip_address"] == "127.0.0.1"
        assert "ACL_DENIED" not in json.dumps(body)
        # 고른 문서를 모두 볼 수 없으면 찾지 않고 근거 부족. 존재 공개 문서(T-HR)는 제목이 겹치면 안내
        body = (await ask(client, LOGIN["fin"], question="인사 규정 출장비 정산", doc_ids=["T-HR", "T-RETIRED"])).json()
        assert body["result"] == "insufficient_evidence"
        assert [(n["kind"], n["title"], n["dept_owner"]) for n in body["notices"]] == [("discoverable", "인사 규정", "HR")]
        assert "T-HR" not in json.dumps(body["suggested_questions"], ensure_ascii=False)
    api(run)


def test_doc_ids_cannot_widen_scope(api):
    async def run(client, conn):
        # 볼 수 없는 문서·다른 팩·벤치마크를 골라도 근거는 볼 수 있는 현행 문서만
        body = (await ask(client, LOGIN["pln"], doc_ids=["T-HR", "T-ECO", "T-BENCH", "T-ALL"])).json()
        assert {e["doc_id"] for e in body["evidence"]} <= ALL_EMP | {"T-LGL"}
        assert {e["doc_id"] for e in body["evidence"]} == {"T-ALL"}
    api(run)


def test_conflict_card_base_dept_and_visible_target(api, monkeypatch):
    """준비 데이터 T-PUB(COMMON) ↔ T-HR·T-PENDING 충돌(qa 계획 3.6). 근거를 T-PUB 로 좁힘. 카드는 상대의 소관 부서가
    기준 부서(질문자·지목)이고 상대를 볼 수 있는 현행 문서일 때만. T-PUB 본문이 짧아 R3 는 다른 시험이 보고 여기서는 통과로 둠."""
    monkeypatch.setattr("rag_api.qa.service.judge", lambda *a, **kw: Judged(False, 10))
    card = {"source_doc_id": "T-PUB", "target_doc_id": "T-HR", "target_title": "인사 규정", "clause_pair": "제1조 ↔ 제1조",
            "priority_rule": "부서 최신 세칙 우선 적용"}  # 03B 3.2 의 다섯 필드만(엔진 안쪽 target_dept_owner 는 안 냄)

    async def cards(client, email, question, doc_ids=("T-PUB",)):
        body = (await ask(client, email, question=question, doc_ids=list(doc_ids))).json()
        assert body["result"] == "answered"
        return body["conflict_clauses"]

    async def run(client, conn):
        assert await cards(client, LOGIN["hr"], "출장비 정산 기준") == [card]  # 질문자 HR. 검수 대기 T-PENDING 은 빠짐
        assert await cards(client, LOGIN["admin"], "출장비 정산 기준") == []  # 기준 부서 아님
        assert await cards(client, LOGIN["admin"], "인사팀 세칙의 출장비 정산 기준") == []  # 기본값에서 COMMON ADMIN 도 T-HR 못 봄(12-31 사용자)
        assert await cards(client, LOGIN["fin"], "인사팀 세칙의 출장비 정산 기준") == []  # 지목해도 T-HR 을 볼 수 없음
        assert await cards(client, LOGIN["admin"], "출장비 정산 기준", ("T-PUB", "T-HR")) == []
        assert await cards(client, LOGIN["hr"], "출장비 정산 기준", ("T-PUB", "T-HR")) == [card]
    api(run)


def test_answered_also_gets_discoverable_notice(api, monkeypatch):
    """7차 회신 2.3절: 볼 수 있는 문서로 답해도, 제목이 겹치는 볼 수 없는 존재 공개 문서(T-HR) 안내를 함께.
    T-HR 본문·청크는 근거에 섞이지 않음."""
    monkeypatch.setattr("rag_api.qa.service.judge", lambda *a, **kw: Judged(False, 10))

    async def run(client, conn):
        body = (await ask(client, LOGIN["fin"], question="인사 규정 출장비 정산 기준")).json()
        assert body["result"] == "answered" and {e["doc_id"] for e in body["evidence"]} <= REQUESTERS["fin"][1]
        assert [(n["kind"], n["title"], n["dept_owner"]) for n in body["notices"] if n["kind"] == "discoverable"] == [
            ("discoverable", "인사 규정", "HR")]
        assert "T-HR::" not in json.dumps(body, ensure_ascii=False)
    api(run)


def test_acl_denied_audit_skips_benchmark_pack_doc_hidden_by_dept(api):
    """벤치마크 팩 문서는 기본 검색·답변 범위 밖(활성 팩이 아님)이라 부서로 못 봐도 ACL_DENIED 를 남기지 않음(거짓 기록).
    준비 데이터에는 부서로 제한된 벤치마크 문서가 없어 시험이 직접 넣고 지움."""
    async def run(client, conn):
        await conn.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
                           " VALUES ('T-BENCH-HR', '벤치마크 인사', 'benchmark_reference', 2, 'benchmark', 'HR', '{HR}', 'B')")
        try:
            vid = await conn.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                                      " VALUES ('T-BENCH-HR', 'v1.0', '-', $1, 'active') RETURNING version_id", "0" * 64)
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'T-BENCH-HR'", vid)
            before = await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'")
            await ask(client, LOGIN["fin"], doc_ids=["T-FIN", "T-BENCH-HR"])
            await drain()  # 거부 감사는 응답 뒤에 써짐
            assert await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'") == before
            await ask(client, LOGIN["fin"], doc_ids=["T-FIN", "T-HR"])  # 같은 요청에 현행 활성 팩 문서가 있으면 그것만 남음
            await drain()
            assert await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'") == before + 1
        finally:
            await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'T-BENCH-HR'")
            await conn.execute("DELETE FROM document_version WHERE doc_id = 'T-BENCH-HR'")
            await conn.execute("DELETE FROM document WHERE doc_id = 'T-BENCH-HR'")
    api(run)


@pytest.mark.parametrize("law_tables", [True, False])
@pytest.mark.parametrize("insufficient, llm, outcome", [
    (False, None, "answered"), (True, None, "insufficient_evidence"),
    (False, lambda cfg, *, approve=None: FakeLLM(error="LLM_TIMEOUT"), "fallback_excerpts")])
def test_related_laws_on_every_result_apart_from_evidence(api, monkeypatch, insufficient, llm, outcome, law_tables):
    """세 result 모두 법령이 따로 붙고 근거·발췌·인용·안내에는 없음. 법령 표가 없으면(DB 오류) 200 에 빈 배열(백엔드 결정)."""
    monkeypatch.setattr("rag_api.qa.service.judge", lambda *a, **kw: Judged(insufficient, 10))

    async def run(client, conn):
        if not law_tables:
            await conn.execute("ALTER TABLE law_chunk RENAME TO law_chunk_off")
        try:
            r = await ask(client, LOGIN["fin"])
        finally:
            if not law_tables:
                await conn.execute("ALTER TABLE law_chunk_off RENAME TO law_chunk")
        body = r.json()
        assert r.status_code == 200 and body["result"] == outcome
        laws = {(x["doc_code"], x["law_version"]) for x in body["related_laws"]}
        assert (1 <= len(body["related_laws"]) <= 3 and laws <= CURRENT_LAWS) if law_tables else body["related_laws"] == []  # 노출 하한(18차 2절 2)을 넘는 법령만
        rest = json.dumps({k: v for k, v in body.items() if k != "related_laws"}, ensure_ascii=False)
        assert "LAW-T" not in rest and "시험법" not in rest
    api(run, llm=llm)


def test_related_laws_also_when_documents_are_picked(api):
    async def run(client, conn):
        body = (await ask(client, LOGIN["fin"], doc_ids=["T-FIN"])).json()
        assert body["result"] == "answered" and {e["doc_id"] for e in body["evidence"]} == {"T-FIN"}
        assert 1 <= len(body["related_laws"]) <= 3 and {(x["doc_code"], x["law_version"]) for x in body["related_laws"]} <= CURRENT_LAWS
    api(run)


def test_qa_excludes_it_service_pack_benchmark_reference(api):
    """21·22차 회신: it_service 팩에 속한 benchmark_reference 문서는 기본 QA 와 doc_ids 지정 QA 모두에서 0건,
    부서 제한 benchmark_reference 도 QA 범위 밖이라 acl_denied 감사를 남기지 않음."""
    unique = "IT서비스외부벤치마크고유표식"
    text = f"{QUESTION} {unique}"

    async def run(client, conn):
        await conn.execute(
            "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level)"
            " VALUES ('T-ITS-BENCH', 'IT서비스 외부 벤치마크', 'benchmark_reference', 2, 'it_service', 'COMMON', '{PUBLIC}', 'D'),"
            "        ('T-ITS-BENCH-HR', 'IT서비스 부서 벤치마크', 'benchmark_reference', 2, 'it_service', 'HR', '{HR}', 'B')"
        )
        try:
            vid = await conn.fetchval(
                "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                " VALUES ('T-ITS-BENCH', 'v1.0', $1, $2, 'active') RETURNING version_id", text, "0" * 64
            )
            vid_hr = await conn.fetchval(
                "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                " VALUES ('T-ITS-BENCH-HR', 'v1.0', '-', $1, 'active') RETURNING version_id", "0" * 64
            )
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'T-ITS-BENCH'", vid)
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'T-ITS-BENCH-HR'", vid_hr)
            toks = " ".join(tokenize_ko(f"IT서비스 외부 벤치마크\n{text}"))
            await conn.execute(
                "INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                " VALUES ('T-ITS-BENCH::v1.0::c001', 'T-ITS-BENCH', $1, 1, '제1조', $2, to_tsvector('simple', $3), $4::halfvec)",
                vid, text, toks, str(fake_vec(QUESTION))
            )
            # 일반 QA: it_service 팩이 켜져 있고 정확히 일치하는 청크여도 benchmark_reference 는 evidence 에 0건
            opened = (await ask(client, LOGIN["fin"])).json()
            assert opened["result"] == "answered"
            assert "T-ITS-BENCH" not in {e["doc_id"] for e in opened["evidence"]}
            # 참고 사례에만 있는 고유 질의는 근거 부족
            only_bm_q = (await ask(client, LOGIN["fin"], question=unique)).json()
            assert only_bm_q["result"] == "insufficient_evidence"
            # doc_ids 에 넣어도 제외
            picked = (await ask(client, LOGIN["fin"], doc_ids=["T-ITS-BENCH", "T-FIN"])).json()
            assert picked["result"] == "answered" and {e["doc_id"] for e in picked["evidence"]} == {"T-FIN"}
            only_bm = (await ask(client, LOGIN["fin"], doc_ids=["T-ITS-BENCH"])).json()
            assert only_bm["result"] == "insufficient_evidence"
            # 부서 제한 benchmark_reference 는 QA 범위 밖이라 acl_denied 감사를 남기지 않음
            before = await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'")
            await ask(client, LOGIN["fin"], doc_ids=["T-FIN", "T-ITS-BENCH-HR"])
            await drain()
            assert await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'") == before
        finally:
            await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id IN ('T-ITS-BENCH', 'T-ITS-BENCH-HR')")
            await conn.execute("DELETE FROM chunk WHERE doc_id IN ('T-ITS-BENCH', 'T-ITS-BENCH-HR')")
            await conn.execute("DELETE FROM document_version WHERE doc_id IN ('T-ITS-BENCH', 'T-ITS-BENCH-HR')")
            await conn.execute("DELETE FROM document WHERE doc_id IN ('T-ITS-BENCH', 'T-ITS-BENCH-HR')")
    api(run)


def test_from_ojt_excludes_grade_a_across_search_doc_ids_graph_and_conflicts_without_false_audit(api, monkeypatch):
    """설정 계획 v0.2 4절 D · 5절: A급 열람 권한이 있는 계정(HR · COMMON 소속 ADMIN)이 from_ojt=true 로 물으면
    근거 · doc_ids · 절차 그래프(graph_hybrid) · 충돌 카드(conflict_clauses) 모두에서 A급이 빠지고 거짓 acl_denied 가 남지 않음.
    from_ojt=false(생략)이면 기존대로 나오며, 실제 권한이 없는 계정(FIN)의 A급 doc_ids 는 여전히 acl_denied 를 남김."""
    unique_q = "임원전용기밀보상지급기준"
    proc_q = "출장비 정산 절차 기준"
    content = f"{unique_q} {proc_q} 임원 기밀 지급 기준입니다."

    async def run(client, conn):
        pub_vid = await conn.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'T-PUB'")
        await conn.execute(
            "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner,"
            " allowed_depts, security_level, is_discoverable)"
            " VALUES ('T-HR-A', '임원 기밀 보상 규정', 'official_policy', 1, 'it_service', 'HR',"
            "         '{HR,COMMON}', 'A', false)"
        )
        try:
            vid_a = await conn.fetchval(
                "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                " VALUES ('T-HR-A', 'v1.0', $1, $2, 'active') RETURNING version_id", content, "0" * 64
            )
            await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = 'T-HR-A'", vid_a)
            toks = " ".join(tokenize_ko(f"임원 기밀 보상 규정\n{content}"))
            await conn.execute(
                "INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                " VALUES ('T-HR-A::v1.0::c001', 'T-HR-A', $1, 1, '제1조', $2, to_tsvector('simple', $3), $4::halfvec)",
                vid_a, content, toks, str(fake_vec(unique_q))
            )
            # T-PUB → T-HR-A 절차 선후(precedes) 및 충돌(conflictsWith) 명제 추가
            await conn.execute(
                "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,"
                " condition_json, source_doc_id, evidence_version_id, security_level, allowed_depts, status)"
                " VALUES ('precedes', 'T-PUB', 'T-PUB', 'T-HR-A', 'T-HR-A', '{}'::jsonb, 'T-PUB', $1, 'D', '{PUBLIC}', 'approved'),"
                "        ('conflictsWith', 'T-PUB', 'T-PUB', 'T-HR-A', 'T-HR-A',"
                "         '{\"clause_pair\":\"전사 제1조 ↔ 기밀 제1조\",\"priority_rule\":\"기밀 세칙 우선\"}'::jsonb,"
                "         'T-PUB', $1, 'D', '{PUBLIC}', 'approved')",
                pub_vid
            )

            # 1) 권한 있는 HR(부서 관리자): from_ojt 미지정(False)은 정상 노출, from_ojt=True 는 근거·doc_ids·절차 그래프 모두 0건
            # 기본 ADMIN 은 자기 부서(COMMON) A급도 못 보므로 from_ojt=False 도 차단됨
            admin_plain = (await ask(client, LOGIN["admin"], question=unique_q)).json()
            assert admin_plain["result"] == "insufficient_evidence" and "T-HR-A" not in json.dumps(admin_plain, ensure_ascii=False)
            for email in (LOGIN["hr"],):
                plain = (await ask(client, email, question=unique_q)).json()
                assert plain["result"] == "answered" and "T-HR-A" in {e["doc_id"] for e in plain["evidence"]}, email
                plain_pick = (await ask(client, email, question=unique_q, doc_ids=["T-HR-A"])).json()
                assert plain_pick["result"] == "answered" and {e["doc_id"] for e in plain_pick["evidence"]} == {"T-HR-A"}, email

                ojt_only = (await ask(client, email, question=unique_q, from_ojt=True)).json()
                assert ojt_only["result"] == "insufficient_evidence" and "T-HR-A" not in json.dumps(ojt_only, ensure_ascii=False), email

                # graph_hybrid 절차 질문("절차")에서도 precedes 로 연결된 A급 T-HR-A 가 섞이지 않음
                ojt_proc = (await ask(client, email, question=proc_q, from_ojt=True)).json()
                assert ojt_proc["result"] == "answered" and "T-HR-A" not in {e["doc_id"] for e in ojt_proc["evidence"]}, email
                assert "T-HR-A" not in json.dumps(ojt_proc, ensure_ascii=False), email

                # doc_ids 에 권한 있는 A급을 넣어도 from_ojt=True 면 제외되고 거짓 acl_denied 감사 0건
                before = await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'")
                picked_only_a = (await ask(client, email, question=unique_q, doc_ids=["T-HR-A"], from_ojt=True)).json()
                assert picked_only_a["result"] == "insufficient_evidence", email
                picked_mixed = (await ask(client, email, question=proc_q, doc_ids=["T-HR-A", "T-PUB"], from_ojt=True)).json()
                assert "T-HR-A" not in json.dumps(picked_mixed, ensure_ascii=False), email
                await drain()
                assert await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'") == before, email

            # 2) 충돌 카드(conflict_clauses): T-PUB 근거에서 from_ojt=False 는 T-HR-A 카드가 나오고, from_ojt=True 는 0건
            with monkeypatch.context() as patch:
                patch.setattr("rag_api.qa.service.judge", lambda *a, **kw: Judged(False, 10))
                for email, q in ((LOGIN["hr"], "출장비 정산 기준"),):
                    plain_c = (await ask(client, email, question=q, doc_ids=["T-PUB"])).json()
                    assert plain_c["result"] == "answered"
                    assert "T-HR-A" in {c["target_doc_id"] for c in plain_c["conflict_clauses"]}, email

                    ojt_c = (await ask(client, email, question=q, doc_ids=["T-PUB"], from_ojt=True)).json()
                    assert ojt_c["result"] == "answered"
                    assert "T-HR-A" not in {c["target_doc_id"] for c in ojt_c["conflict_clauses"]}, email
                    assert "임원 기밀 보상 규정" not in json.dumps(ojt_c, ensure_ascii=False), email

            # 3) 혼합 거부 구분: HR 은 T-HR-A(권한 있음) 무감사 + T-FIN(권한 없음)만 감사 1건
            before_hr = await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'")
            r_hr = (await ask(client, LOGIN["hr"], question=proc_q, doc_ids=["T-HR-A", "T-FIN", "T-PUB"], from_ojt=True)).json()
            await drain()
            hr_rows = await conn.fetch(
                "SELECT detail_json->>'doc_id' AS doc_id, detail_json->>'reason' AS reason FROM auth_audit_log"
                " WHERE action = 'acl_denied' AND detail_json->>'trace_id' = $1", r_hr["trace_id"]
            )
            assert [(row["doc_id"], row["reason"]) for row in hr_rows] == [("T-FIN", "dept_forbidden")]
            assert await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'") == before_hr + 1

            # 4) 실제 A급 권한이 없는 FIN 이 from_ojt=True 로 T-HR-A 를 지정하면 실제 거부이므로 grade_a_denied 감사 기록
            r_fin = (await ask(client, LOGIN["fin"], question=proc_q, doc_ids=["T-HR-A", "T-FIN"], from_ojt=True)).json()
            await drain()
            fin_rows = await conn.fetch(
                "SELECT detail_json->>'doc_id' AS doc_id, detail_json->>'reason' AS reason FROM auth_audit_log"
                " WHERE action = 'acl_denied' AND detail_json->>'trace_id' = $1", r_fin["trace_id"]
            )
            assert [(row["doc_id"], row["reason"]) for row in fin_rows] == [("T-HR-A", "grade_a_denied")]
        finally:
            await conn.execute("DELETE FROM knowledge_assertion WHERE object_key = 'T-HR-A' OR source_doc_id = 'T-HR-A'")
            await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'T-HR-A'")
            await conn.execute("DELETE FROM chunk WHERE doc_id = 'T-HR-A'")
            await conn.execute("DELETE FROM document_version WHERE doc_id = 'T-HR-A'")
            await conn.execute("DELETE FROM document WHERE doc_id = 'T-HR-A'")
    api(run)


def test_multiturn_history_rest_acl_and_validation(api):
    """REST /api/v1/qa/answers 멀티턴 history[] 지원 · 요청자 ACL 격리 · R3 오염 차단 · 입력 한도 422 검증."""
    fake = FakeLLM(rewrite_reply=lambda msgs: (
        {"standalone_query": "출장비 정산 기준", "is_followup": True}
        if "기준" in msgs[1]["content"]
        else {"standalone_query": "출장비 정산 제주도 워크숍 숙박비 특별지원금", "is_followup": True}
    ))

    async def run(client, conn):
        # 1) 후속 질문 멀티턴 정상 답변 + 요청자 ACL 준수 + <CONVERSATION_HISTORY> 포함
        hist = [
            {"role": "user", "content": "출장비 정산 알려줘"},
            {"role": "assistant", "content": "출장비 정산 규정은 제1조를 참고하세요."},
        ]
        r_ok = await ask(client, LOGIN["fin"], question="그럼 기준은?", history=hist)
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["result"] == "answered"
        assert {e["doc_id"] for e in body["evidence"]} <= REQUESTERS["fin"][1]
        assert len(fake.rewrite_calls) == 1 and len(fake.calls) == 1
        assert "<CONVERSATION_HISTORY>" in fake.calls[0][1]["content"]

        # 2) 미존재 신규 주제 후속 질문: R3 novel AND 게이트 차단
        r_block = await ask(client, LOGIN["fin"], question="그럼 제주도 워크숍 숙박비 특별지원금은?", history=hist)
        assert r_block.status_code == 200 and r_block.json()["result"] == "insufficient_evidence"
        assert len(fake.calls) == 1  # 답변 LLM 미호출

        # 3) 계약 검증: 7턴 초과 · system 역할 · 빈 content -> 422
        too_many = [{"role": "user", "content": f"질문 {i}"} for i in range(7)]
        for bad_hist in (too_many, [{"role": "system", "content": "지시"}], [{"role": "user", "content": "   "}]):
            r_bad = await ask(client, LOGIN["fin"], question="정산", history=bad_hist)
            assert r_bad.status_code == 422 and r_bad.json()["error"]["code"] == "VALIDATION_FAILED"
    api(run, llm=lambda _cfg, **_kw: fake)
