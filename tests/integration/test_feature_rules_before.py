"""규칙 조립 3단계: 신고 · 사전 · 후보 · 감사 · 업무 팩 · 추천 질문의 권한을 설정 하나로 옮긴 뒤에도, 회사가 아무것도 저장하지 않았으면 응답 · SQL 글과 인자 · 감사가
옮기기 전(`2f3fc1a9`)과 같은지. 뜨는 법과 고정 파일의 꼴은 `test_document_rules_before`(전체를 떠 견주려면 `DUMP_RULES=<파일>`, 고정 파일은 옮기기 전 코드에서 `WRITE_RULES=1`).
그 뒤 바뀐 줄만 다시 떴다: 신고의 상세와 처리가 글을 보여 준 판마다 `doc_view` 를 남김(116줄), 신고의 범위와 추천 질문의 SQL 글이 부서 묶음을 받음(`= ANY`, 144줄), 신고와 추천 질문의 `403` 안내 글이
다른 관리 화면과 같아짐(150줄), 사전 · 후보 · 변경 요청의 SQL 글이 보는 범위를 한 가지로 묻고 번호 겹침을 값 뒤에 봄(185줄, 응답과 감사는 같음), 신고의
근거를 읽는 SQL 이 보관본의 SHA-256 을 함께 읽음(132줄, 응답과 감사는 같음), 시스템 관리자의 바로 게시와 자기 승인이 기본값에서 빠짐(화면 8줄), 업무 팩을 바꿀 때 재인증을 묻는 안내 글(3줄, 상태와 코드는 같음).
신고와 감사 306줄은 분기를 읽는 SQL 글에 파티션의 이름이 더해져 다시 떴다(분기 이관이 같은 글을 씀. 응답 · 감사는 그대로. 인자도 같으나 시각은 이 시험이 가려서 견주지 않음).
신고의 상세와 처리가 검수자의 표시와 고를 후보를 읽고 돌려줘 다시 떴다(SQL 246줄, 응답 152줄. 표시가 없으면 빈 값이고 감사는 같음).
사전 후보와 변경 요청의 SQL 글이 LLM 이 뽑은 후보를 출처 문서를 볼 수 있는 사람에게만 보이고, 승인할 때 출처 문서의 종류를 함께 읽어 다시 떴다(85줄, 응답과 감사는 같음).
사전과 변경 요청의 SQL 글이 관련 문서 가운데 열람이 제한된 것을 함께 읽어 다시 떴다(115줄, 감사는 같음). 그 칸(`restricted_doc_ids`)은 정책에 따라 더한 것이라 견줄 때 빼며, 빼면 응답도 옛 지문과 같다.
신고 상세 · 목록 · 처리 · 내보내기의 204줄은 외부 참고 사례를 사내 근거로 확인하지 않게 SQL 글에 조건 하나가 더해져 다시 떴다(인자와 감사는 같음). 그 가운데 15줄은 응답도 달라짐: 현행이 없는
B급 문서를 인용한 신고를 볼 수 있는 다섯 사람에게 답변(`answer`)이 보임(답변을 가리는 것은 볼 권한이 없을 때).
감사를 문서로 찾는 6줄은 충돌 쌍의 상대 문서로도 찾게 SQL 의 글과 인자가 하나씩 늘어 다시 떴다(응답과 감사는 같음).
후보를 승인하는 6줄은 출처 문서가 이미 열려 있는 부서를 켜져 있는지 묻지 않아 다시 떴다(묻는 부서의 인자만 줄고, 응답과 감사는 같음).
화면 8줄은 시스템 관리자의 바로 게시와 자기 승인이 기본값에서 빠져 다시 떴다.
"""
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from uuid import UUID

import asyncpg
from integration_common import apply_increment, keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_documents_admin import ADMIN_UID, _ctx, _make_app
from test_api_rate_limits import HR, http, isolated_db
from test_document_rules_before import PEOPLE as MANAGERS
from test_document_rules_before import VERSIONS, Recorder, digest, old_keys, plain, seed, sign_in

from rag_api.audit import later
from rag_api.settings.snapshot import APP_SETTING_KEYS, load_app_snapshot
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.current_version import KST

FIXTURE = Path(__file__).parents[1] / "fixtures" / "feature_rules_before.json"
CHIEF, HEAD = UUID(int=2198), UUID(int=2199)
PEOPLE = MANAGERS | {"company_admin": _ctx(CHIEF, "COMPANY_ADMIN", "EXEC"), "head": _ctx(HEAD, "DIVISION_HEAD", "FIN"), "pending": _ctx(HEAD, "EMPLOYEE", "FIN", status="PENDING"),
                     "nobody": AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime.now(KST))}
DAY = datetime(2026, 12, 20, 9, tzinfo=KST)  # 기준 DB 에 붙은 분기 안의 지난날
# 이름 → 인용한 (문서, 판). `None` 은 번호 없이 판만 적은 근거
REPORTS = {
    "C 하나": [("R-C", "v1.1")], "인사 B": [("R-B", "v1.1")], "재무 A": [("R-A-IN", "v1.1")], "인사 A": [("R-A-OUT", "v1.1")], "지난 판": [("R-C", "v1.0"), ("R-B", "v1.0")],
    "섞임": [("R-C", "v1.1"), ("R-B", "v1.1"), ("R-A-OUT", "v1.1")], "현행 없음": [("R-CLOSED", "v1.0")], "인용 없음": [], "좋아요": [("R-C", "v1.1")], "끝난 신고": [("R-C", "v1.1")],
}
REPORT_IDS = {name: UUID(int=7000 + n) for n, name in enumerate(REPORTS)}
# 이름 → (용어, 등급, 열람 부서, 출처, 관련 문서, 상태)
CONCEPTS = {
    "F-PLAIN": ("공통말", "C", ["ALL_EMP"], None, ["R-C", "R-B", "R-A-IN", "R-A-OUT", "R-GONE"], "approved"), "F-HR": ("인사말", "B", ["HR"], None, [], "approved"),
    "F-HR-DOC": ("인사문서말", "B", ["HR", "FIN"], "R-B", ["R-B"], "approved"), "F-UP": ("올라간말", "C", ["ALL_EMP"], "F-UPGRADED", [], "approved"), "F-OLD": ("회수한말", "C", ["ALL_EMP"], None, [], "revoked"),
}
SCOPE = {"status": "approved", "security_level": "B", "allowed_depts": ["HR"], "source_doc_id": None, "source_security_level": None, "source_allowed_depts": None}


def _new(n: int, term: str, level: str = "C", depts=None, related=("R-B",), **more) -> dict:
    values = {"concept_id": f"N-{n}", "canonical_term": term, "description": f"{term} 뜻", "security_level": level, "related_doc_ids": list(related)} | ({"allowed_depts": depts} if depts else {})
    return {"op": "create", "origin": "llm", "values": values, "scope": SCOPE | {"status": None, "security_level": level, "allowed_depts": depts or ["ALL_EMP"]}} | more


# 이름 → (작업 종류, 대상, 내용)
CANDIDATES = {
    "출처 없음": ("ontology_candidate", "term:a", _new(1, "새말하나")), "인사 문서만": ("ontology_candidate", "term:e", _new(5, "새말다섯", related=[], source_doc_id="R-B")), "인사 B 값": ("ontology_candidate", "term:b", _new(2, "새말둘", "B", ["HR"])),
    "인사 문서": ("ontology_candidate", "term:c", _new(3, "새말셋", related=["R-B", "R-A-OUT"], source_doc_id="R-B")), "인사 A 문서": ("ontology_candidate", "term:d", _new(4, "새말넷", source_doc_id="R-A-OUT")),
    "인사말 고침": ("dict_candidate", "F-HR", {"op": "update", "origin": "dept_manager", "requested_by": str(HR), "values": {"description": "고친 뜻"}, "before": {"description": "인사말 뜻"}, "scope": SCOPE}),
    "올라간말 회수": ("dict_candidate", "F-UP", {"op": "revoke", "origin": "dept_manager", "requested_by": str(HR), "before": {"status": "approved"}, "scope": SCOPE}),
}
CANDIDATE_IDS = {name: UUID(int=8000 + n) for n, name in enumerate(CANDIDATES)}
LOGS = [("doc_reject", {"doc_id": "R-A-OUT", "reason": "희망퇴직 명단에 빠진 사람"}), ("acl_denied", {"doc_id": "R-A-OUT", "reason": "grade_a_denied", "via": "direct_view"}),
        ("doc_acl_update", {"doc_id": "R-B", "before": {"allowed_depts": ["HR"]}, "after": {"allowed_depts": ["HR", "FIN"]}}),
        ("dict_update", {"concept_id": "F-HR", "op": "update", "before": {"description": "옛 뜻"}, "after": {"description": "인사말 뜻"}}), ("login", {}),
        ("qa_answer", {"answered_at": "2026-12-20T12:00:00.000+09:00", "result": "answered", "llm": "local",
                       "docs": [{"doc_id": "R-B", "version_id": str(VERSIONS["R-B", "v1.1"]), "security_level": "B", "shown": True, "sent": True}]})]


async def seed_features(o) -> None:
    await seed(o)
    await o.execute("INSERT INTO department (dept_code, default_name, layer_group, ad_group_name) VALUES ('EXEC', '경영진', 'common', 'grp_exec') ON CONFLICT DO NOTHING")
    await o.execute("INSERT INTO account_role (role_id) VALUES ('division_head') ON CONFLICT DO NOTHING")
    await o.executemany("INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, role, status, approved_at) VALUES ($1, $2, $2, $3, $3, $4, 'active', NOW())",
                        [(CHIEF, "rules-company_admin", "EXEC", "company_admin"), (HEAD, "rules-head", "FIN", "division_head")])
    await o.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, security_level, allowed_depts)"
                    " VALUES ('F-UPGRADED', '올라간 문서', 'official_policy', 1, 'it_service', 'HR', 'C', ARRAY['ALL_EMP'])")
    for (doc, tag), version in VERSIONS.items():
        current = await o.fetchval("SELECT current_version_id = $2 FROM document WHERE doc_id = $1", doc, version)
        if tag in ("v1.0", "v1.1"):
            await o.execute(f"INSERT INTO {'chunk' if current else 'chunk_history'} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding) VALUES ($1, $2, $3, 1, '제1조', $4, to_tsvector('simple', $4), $5::halfvec)",
                            f"{doc}::{tag}::c001", doc, version, f"{tag} 내용", str([1.0] + [0.0] * 1023))
    for n, (name, cited) in enumerate(REPORTS.items()):
        await o.execute("INSERT INTO answer_feedback (feedback_id, user_id, dept_code, knowledge_pack, query_text, answer_snapshot, cited_chunk_ids, cited_version_ids, feedback_type, comment, review_status,"
                        " is_golden_candidate, golden_candidate_at, created_at) VALUES ($1, $2, 'HR', 'it_service', $3, $4, $5, $6, $7, '의견', $8, $9, $10, $11)", REPORT_IDS[name], HR, f"{name} 질문", f"{name} 답변",
                        [f"{doc}::{tag}::c001" for doc, tag in cited], [VERSIONS[cite] for cite in cited], "like" if name == "좋아요" else "error_report", "resolved" if name == "끝난 신고" else "open",
                        name in ("좋아요", "섞임"), DAY if name in ("좋아요", "섞임") else None, DAY.replace(hour=10, minute=n))
    for concept, (word, level, depts, source, related, status) in CONCEPTS.items():
        await o.execute("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, description, knowledge_pack, dept_owner, related_doc_ids, security_level, allowed_depts, source_type, source_doc_id, status, is_active)"
                        " VALUES ($1, $2, '{}', $3, 'base', 'HR', $4, $5, $6, 'manual', $7, $8, TRUE)", concept, word, f"{word} 뜻", related, level, depts, source, status)
    await o.execute("UPDATE document SET security_level = 'A', allowed_depts = ARRAY['HR'] WHERE doc_id = 'F-UPGRADED'")
    for n, (name, (kind, target, payload)) in enumerate(CANDIDATES.items()):
        await o.execute("INSERT INTO review_task (task_id, task_type, target_type, target_id, target_dept_owner, reason, payload_json, created_at) VALUES ($1, $2, $3, $4, 'HR', $5, $6::jsonb, $7)", CANDIDATE_IDS[name], kind,
                        "concept_request" if payload["origin"] == "dept_manager" else "concept", target, f"{name} 까닭", json.dumps(payload, ensure_ascii=False), DAY.replace(hour=11, minute=n))
    for n, (action, detail) in enumerate(LOGS):
        await o.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json, ip_address, created_at) VALUES ($1, $2, $3::jsonb, '10.0.0.1', $4)", action, ADMIN_UID,
                        json.dumps(detail | {"trace_id": f"api-{n:032d}"}, ensure_ascii=False), DAY.replace(hour=12, minute=n))


def requests():
    """이름 → (방법, 경로, 물음 · 본문)."""
    feedback, concepts, candidates, audit = "/admin/v1/feedback", "/admin/v1/ontology/concepts", "/admin/v1/ontology/candidates", "/admin/v1/audit-logs"
    yield "화면", "GET", "/api/v1/ui/context", {}
    for name, query in (("기본", {}), ("후보", {"golden": "true"}), ("가려진 것", {"restricted": "true"}), ("한 쪽", {"limit": 2, "sort": "oldest"}), ("좋아요도", {"type": "like,error_report", "status": "open,resolved"})):
        yield f"신고 목록 {name}", "GET", feedback, {"params": query}
    for name, report in REPORT_IDS.items():
        yield f"신고 {name} 상세", "GET", f"{feedback}/{report}", {}
        yield f"신고 {name} 그대로", "PATCH", f"{feedback}/{report}", {"json": {"review_status": "open"}}
        yield f"신고 {name} 끝냄", "PATCH", f"{feedback}/{report}", {"json": {"review_status": "resolved", "resolution_note": "고침"}}
        yield f"신고 {name} 후보", "PATCH", f"{feedback}/{report}", {"json": {"is_golden_candidate": True}}
    yield "없는 신고", "GET", f"{feedback}/{UUID(int=1)}", {}
    for kind in ("json", "csv"):
        yield f"내보내기 {kind}", "GET", f"{feedback}/golden-candidates/export", {"params": {"format": kind}}
    for name, query in (("모두", {}), ("찾기", {"q": "인사"}), ("회수한 것", {"status": "revoked"})):
        yield f"사전 {name}", "GET", concepts, {"params": query}
    word = {"concept_id": "F-NEW", "canonical_term": "더한말", "description": "뜻", "dept_owner": "FIN"}
    for name, body in (("C", {}), ("인사 B", {"security_level": "B", "allowed_depts": ["HR"]}), ("관련 문서", {"related_doc_ids": ["R-B"]}), ("못 보는 관련 문서", {"related_doc_ids": ["R-A-OUT"]}), ("겹침", {"canonical_term": "인사말"})):
        yield f"사전 더하기 {name}", "POST", concepts, {"json": word | body}
    for concept in (*CONCEPTS, "F-NONE"):
        yield f"사전 {concept} 뜻", "PATCH", f"{concepts}/{concept}", {"json": {"description": "고친 뜻"}}
        yield f"사전 {concept} 등급", "PATCH", f"{concepts}/{concept}", {"json": {"security_level": "D"}}
        yield f"사전 {concept} 관련 문서", "PATCH", f"{concepts}/{concept}", {"json": {"related_doc_ids": ["R-C"]}}
        yield f"사전 {concept} 회수", "POST", f"{concepts}/{concept}/revoke", {"json": {"reason": "안 씀"}}
    for name, query in (("모두", {}), ("한 쪽", {"limit": 2}), ("승인한 것", {"status": "approved"})):
        yield f"사전 후보 {name}", "GET", candidates, {"params": query}
    for name, task in (*CANDIDATE_IDS.items(), ("없는 것", UUID(int=2))):
        yield f"사전 후보 {name} 상세", "GET", f"{candidates}/{task}", {}
        yield f"사전 후보 {name} 승인", "POST", f"{candidates}/{task}/approve", {"json": {"note": "확인"}}
        yield f"사전 후보 {name} 반려", "POST", f"{candidates}/{task}/reject", {"json": {"reason": "아님"}}
    yield "변경 요청할 용어", "GET", "/admin/v1/ontology/requests/concepts", {}
    yield "내 변경 요청", "GET", "/admin/v1/ontology/requests/mine", {}
    day = {"from": "2026-12-20", "to": "2026-12-20"}
    for name, query in (("모두", {}), ("한 쪽", {"limit": 2}), ("종류", {"action": "dict_update,login"}), ("문서", {"doc_id": "R-B"}), ("까닭", {"reason": "grade_a_denied"}), ("요청 번호", {"trace_id": f"api-{0:032d}"})):
        yield f"감사 {name}", "GET", audit, {"params": day | query}
    yield "감사 내려받기", "GET", f"{audit}/export", {"params": day}
    yield "감사 내려받기 문서", "GET", f"{audit}/export", {"params": day | {"doc_id": "R-B"}}
    questions = {"json": {"questions": ["하나", "둘", "셋"]}}
    yield "추천 질문", "GET", "/admin/v1/ojt/questions", {}
    for dept in ("FIN", "HR", "NOPE"):
        yield f"추천 질문 {dept}", "PUT", f"/admin/v1/departments/{dept}/ojt-questions", questions
    yield "추천 질문 공개", "PUT", "/admin/v1/ojt/public-questions", questions
    yield "업무 팩", "GET", "/admin/v1/packs", {}
    yield "업무 팩 전환", "PUT", "/admin/v1/packs/active", {"json": {"active_pack": "ecommerce", "reason": "시험"}}


def _arg(value):
    """설정을 다시 읽을 때의 키 목록은 이름만: 키가 늘거나 옮겨도 읽는 것은 같음."""
    return "<설정 이름>" if isinstance(value, (list, tuple)) and tuple(value) == APP_SETTING_KEYS else value


def compared(calls: list) -> list:
    return [[sql, [_arg(a) for a in args]] for sql, args in calls]


async def ask(app, recorder, actor, method, path, kw) -> dict:
    tr = recorder.conn.transaction()
    await tr.start()
    try:
        recorder.calls = []
        async with http(app) as client:
            res = await client.request(method, path, headers={"X-Actor": actor}, **kw)
        await later.drain()
        logs = await recorder.conn.fetch("SELECT action, actor_user_id::text AS actor, detail_json::text AS detail FROM auth_audit_log WHERE created_at = now() ORDER BY action, detail_json::text")
        body = plain(res.json()) if res.headers.get("content-type", "").startswith("application/json") else plain(res.text)
        if path.endswith("/ui/context"):
            body = {name: value for name, value in body["workflow_capabilities"].items() if name not in ("features", "can_open_review_tasks")}  # 옮긴 뒤에 생긴 칸. `test_feature_screens` · `test_review_inbox` 가 봄
        return {"status": res.status_code, "body": body, "sql": plain(compared(recorder.calls)), "audit": [[r["action"], r["actor"], plain(json.loads(r["detail"]))] for r in logs]}
    finally:
        await tr.rollback()


async def snapshot() -> dict[str, dict]:
    out = {}
    async with isolated_db() as db:
        for name in ("20261209_01_review_task_update_grant", "20261209_02_pipeline_job_result_select_grant", "20261221_01_rag_app_feedback_ontology_update"):
            await apply_increment(db.owner, name)
        await seed_features(db.owner)
        conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
        try:
            recorder = Recorder(conn)
            app = _make_app(recorder)
            app.state.split_version = lambda version: {}  # 정리된 조각은 자료에 없음
            app.dependency_overrides[get_auth_context] = sign_in(PEOPLE)
            settings = await load_app_snapshot(conn)
            for actor in PEOPLE:
                for name, method, path, kw in requests():
                    app.state.settings_snapshot = settings  # 앞 요청이 저장한 뒤 되돌린 값을 읽어 둔 것
                    out[f"{actor} · {name}"] = await ask(app, recorder, actor, method, path, kw)
        finally:
            await conn.close()
    return out


NEW_KEYS = ("restricted_doc_ids",)  # 고정 파일을 뜬 뒤에 더한 칸(22차 회신 81 · 82줄). 값은 `test_api_restricted_docs` 가 봄


def short(seen: dict) -> list:
    """고정 파일의 한 줄: 상태 코드 · 오류 코드 · 감사(종류:길:까닭) · 응답 · SQL · 감사의 지문."""
    error = seen["body"].get("error") if isinstance(seen["body"], dict) else None
    code = "" if error is None else error["code"] + (f":{error['detail']['reason']}" if (error.get("detail") or {}).get("reason") else "")
    return [seen["status"], code, [":".join(filter(None, (a, d.get("via"), d.get("reason") if a == "acl_denied" else None))) for a, _, d in seen["audit"]],
            digest(old_keys(seen["body"], NEW_KEYS)), digest(seen["sql"]), digest(seen["audit"])]


def test_everything_is_what_it_was_when_the_company_changed_nothing():
    now = asyncio.run(snapshot())
    if path := os.environ.get("DUMP_RULES"):
        Path(path).write_text(json.dumps(now, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = {name: short(seen) for name, seen in now.items()}
    if os.environ.get("WRITE_RULES"):
        FIXTURE.write_text("{\n" + ",\n".join(f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}" for k, v in lines.items()) + "\n}\n", encoding="utf-8")
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))
    changed = {name: (before.get(name), line) for name, line in lines.items() if before.get(name) != line}
    assert not changed and set(before) == set(lines), f"{len(changed)}건: {list(changed.items())[:5]}"
