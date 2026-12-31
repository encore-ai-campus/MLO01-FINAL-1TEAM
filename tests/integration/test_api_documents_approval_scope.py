"""승인 열람 범위(문서 현행 열람 값 ⊆ 대기 판 머리말 범위) 회귀 시험: 접수 409 · 워커 재확인 · 승인 뒤 원문 · 검색 미리보기.

시험 DB 계정은 FIN · HR 둘이라 계획 표의 "IT 전용" 대기 판을 FIN 전용으로 둔다(IT → FIN, HR → HR).
"""
import asyncio
import json
import uuid
from datetime import date

from fakes import real_tokenizer_path
from fastapi import Request
from integration_common import FakeEmbedder
from test_api_documents_admin import ADMIN_UID, DOCS, _ctx, _insert_doc, _insert_ver, _make_app, _seed_users
from test_api_documents_restore import _apply_pr6_increments, _full_header
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool
from test_pipeline_management import one
from test_pipeline_worker import CountingEmbedder

from rag_api.rules import values as rules
from rag_api.knowledge_engine.pg_backend import build_pg_search
from rag_pipeline.worker import Worker
from rag_shared.auth_context import get_auth_context
from rag_shared.embed_tokens import load_tokenizer

ACTORS = {
    "admin": _ctx(ADMIN_UID, "COMPANY_ADMIN", "COMMON"),
    "fin_emp": _ctx(FIN, "EMPLOYEE", "FIN"),
    "hr_emp": _ctx(HR, "EMPLOYEE", "HR"),
    "fin_mgr": _ctx(FIN, "DEPT_MANAGER", "FIN"),
}


def _app(pool):
    app = _make_app(pool)
    app.state.engine = build_pg_search(pool, FakeEmbedder(), app.state.cfg, waits=False).engine
    app.state.rules = rules.load(app.state.cfg.rules_path)
    app.state.departments = {"FIN": "재무", "HR": "인사", "COMMON": "공통"}

    async def auth(request: Request):
        return ACTORS[request.headers.get("x-actor", "admin")]

    app.dependency_overrides[get_auth_context] = auth
    return app


async def _seed(owner, did, doc_depts, pend_depts):
    """현행 v1.0(문서 열람 값 그대로, 옛 문구) + 수동 검수 대기 v1.1(머리말 B급 `pend_depts`, 새 문구)."""
    await _insert_doc(owner, did, "승인 범위", dept="FIN", level="B", allowed=doc_depts,
                      review_needed=True, review_reason="low_confidence")
    cur = await _insert_ver(owner, did, "v1.0", "active", current=True, chunk_table="chunk",
                            head=_full_header(did, title="승인 범위", allowed=list(doc_depts), level="B"),
                            body=f"# 현행\n옛문구{did.replace('-', '')} 내용\n", start=date(2026, 1, 1))
    pend = await _insert_ver(owner, did, "v1.1", "pending_review", chunk_table="chunk_history",
                             head=_full_header(did, title="승인 범위", allowed=list(pend_depts), level="B",
                                               start="2026-06-01", method="manual_frontmatter"),
                             body=f"# 개정\n새문구{did.replace('-', '')} 내용\n", start=date(2026, 6, 1))
    await owner.execute("UPDATE document_version SET sync_quarter = '2026-Q2' WHERE version_id = $1", pend)
    return cur, pend


def test_approval_scope_post_worker_and_what_each_department_reads():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            cases = {  # 문서 현행 열람 부서, 대기 판 머리말 부서(모두 B급)
                "SCP-MATCH-001": (["FIN"], ["FIN"]),
                "SCP-ORDB-001": (["HR", "FIN"], ["FIN", "HR"]),
                "SCP-ORDA-001": (["FIN", "HR"], ["FIN", "HR"]),
                "SCP-WIDEB-001": (["FIN", "HR"], ["FIN"]),
                "SCP-WIDEA-001": (["FIN"], ["FIN"]),
                "SCP-RECHK-001": (["FIN", "HR"], ["FIN"]),
                "SCP-FIT-001": (["FIN", "HR"], ["FIN"]),
                "SCP-NARROW-001": (["FIN"], ["FIN", "HR"]),
                "SCP-POL-001": (["FIN", "HR"], ["FIN"]),  # FIN 부서 관리자가 직접 올린 판(문서 정책상 본인 승인 막힘)
            }
            ver = {did: await _seed(owner, did, *depts) for did, depts in cases.items()}
            await owner.execute("UPDATE document_version SET uploaded_by = $1 WHERE version_id = $2", FIN, ver["SCP-POL-001"][1])

            def count(sql, *args):
                return owner.fetchval(sql, *args)

            async def jobs_audits(did):
                return (await count("SELECT count(*) FROM pipeline_job WHERE doc_id = $1 AND job_type = 'restore'", did),
                        await count("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_approve'"
                                    " AND detail_json->>'doc_id' = $1", did))

            async with role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_pipeline", max_size=2) as pipe_pool:
                worker = Worker(pipe_pool, None, CountingEmbedder(), load_tokenizer(real_tokenizer_path()),
                                archive_store=None)
                async with http(_app(app_pool)) as client:
                    def approve(did):
                        return client.post(f"{DOCS}/{did}/versions/{ver[did][1]}/approve", headers={"X-Actor": "admin"})

                    async def outcome(res):
                        await one(worker, pipe_pool)
                        st = (await client.get(res.json()["status_url"], headers={"X-Actor": "admin"})).json()
                        return st["state"], st["result_code"]

                    async def reads(did, actor):
                        """(원문 상태, 원문에 새 문구, 원문에 옛 문구, 검색 미리보기에 새 문구)"""
                        key = did.replace("-", "")
                        h = {"X-Actor": actor}
                        doc = await client.get(f"/api/v1/documents/{did}", headers=h)
                        found = await client.post("/api/v1/search/documents", json={"query": f"새문구{key}", "limit": 30},
                                                  headers=h)
                        assert found.status_code == 200, found.text
                        hit = f"새문구{key}" in found.text  # 미리보기(snippet)에 새 문구가 보이는지
                        return doc.status_code, f"새문구{key}" in doc.text, f"옛문구{key}" in doc.text, hit

                    def conflict(res):
                        return res.status_code == 409 and res.json()["error"]["detail"] == {"reason": "APPROVAL_ACL_CONFLICT"}

                    # 승인 버튼: 상세 · 검수 목록 모두 문서가 대기 판보다 넓으면 false
                    fits = {did: not (set(doc) - set(pend)) for did, (doc, pend) in cases.items()}
                    for did in cases:
                        det = await client.get(f"{DOCS}/{did}", headers={"X-Actor": "admin"})
                        assert det.json()["pending"]["can_approve"] is fits[did], did
                    listed = await client.get(DOCS, params={"view": "review"}, headers={"X-Actor": "admin"})
                    assert {d["doc_id"]: d["pending"]["can_approve"] for d in listed.json()["documents"]
                            if d["doc_id"] in cases} == fits

                    # #161 문서 정책 403(본인 승인)이 범위 409 보다 먼저: 정책에 막힌 사람에게 범위 사유를 알리지 않음
                    own = await client.post(f"{DOCS}/SCP-POL-001/versions/{ver['SCP-POL-001'][1]}/approve",
                                            headers={"X-Actor": "fin_mgr"})
                    assert (own.status_code, own.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
                    assert conflict(await approve("SCP-POL-001"))  # 같은 판을 ADMIN 이 승인하면 범위 409
                    assert await jobs_audits("SCP-POL-001") == (0, 0)

                    # 일치 · 부서 순서만 다름(접수 전) · 문서가 더 좁음 → 202 · done, 허용 부서만 새 판
                    for did in ("SCP-MATCH-001", "SCP-ORDB-001", "SCP-NARROW-001"):
                        res = await approve(did)
                        assert res.status_code == 202, (did, res.text)
                        assert await outcome(res) == ("done", None), did
                    assert await reads("SCP-MATCH-001", "fin_emp") == (200, True, False, True)
                    assert (await reads("SCP-MATCH-001", "hr_emp"))[1:] == (False, False, False)
                    assert await reads("SCP-ORDB-001", "hr_emp") == (200, True, False, True)
                    assert await reads("SCP-NARROW-001", "fin_emp") == (200, True, False, True)
                    assert (await reads("SCP-NARROW-001", "hr_emp"))[1:] == (False, False, False)
                    assert list(await count("SELECT allowed_depts FROM document WHERE doc_id = 'SCP-NARROW-001'")) == ["FIN"]

                    # 부서 순서만 바뀜(접수 뒤): 같은 집합으로 순서만 다르게 저장돼도 done
                    res = await approve("SCP-ORDA-001")
                    assert res.status_code == 202
                    await owner.execute("UPDATE document SET allowed_depts = ARRAY['HR','FIN'] WHERE doc_id = 'SCP-ORDA-001'")
                    assert await outcome(res) == ("done", None)
                    assert await reads("SCP-ORDA-001", "hr_emp") == (200, True, False, True)

                    # 문서에 HR 추가(접수 전) → 409, 작업 · 감사 0건, 현행 판 그대로
                    assert conflict(await approve("SCP-WIDEB-001"))
                    assert await jobs_audits("SCP-WIDEB-001") == (0, 0)
                    assert await reads("SCP-WIDEB-001", "hr_emp") == (200, False, True, False)

                    # 문서에 HR 추가(접수 뒤) → 기존 요청 비교로 skipped, HR 에 새 문구 없음
                    res = await approve("SCP-WIDEA-001")
                    assert res.status_code == 202
                    r_acl = await client.patch(f"{DOCS}/SCP-WIDEA-001/acl", headers={"X-Actor": "admin"},
                                               json={"security_level": "B", "allowed_depts": ["FIN", "HR"]})
                    assert r_acl.status_code == 200
                    assert r_acl.json()["pending"]["can_approve"] is False  # 확대 직후 응답의 승인 버튼
                    assert await outcome(res) == ("skipped", "SKIP:STATE_CHANGED")
                    assert await reads("SCP-WIDEA-001", "hr_emp") == (200, False, True, False)

                    # 워커 재확인: DB 직접 조작으로 배포 전(접수 판정 없던 때) 들어온 작업을 흉내 냄.
                    # 요청 때 값 = 지금 문서 값(FIN · HR)이라 요청 비교는 통과하고, 새 워커 판정만 막는다.
                    did, (cur, pend) = "SCP-RECHK-001", ver["SCP-RECHK-001"]
                    snapshot = {"current_version_id": str(cur), "current_effective_to": None, "security_level": "B",
                                "allowed_depts": ["FIN", "HR"], "is_discoverable": False, "dept_owner": "FIN"}
                    job = uuid.uuid4()
                    await owner.execute(
                        "INSERT INTO pipeline_job (job_id, job_type, job_status, doc_lineage_key, doc_id, target_version_id,"
                        " restore_payload) VALUES ($1, 'restore', 'pending', $2, $2, $3, $4::jsonb)",
                        job, did, pend, json.dumps({"kind": "approve", "doc_id": did, "version_id": str(pend), **snapshot,
                                                    "requested_by": str(ADMIN_UID)}),
                    )
                    await owner.execute(
                        "INSERT INTO auth_audit_log (action, actor_user_id, detail_json) VALUES ('doc_approve', $1, $2::jsonb)",
                        ADMIN_UID, json.dumps({"doc_id": did, "version_id": str(pend), "job_id": str(job), "deferred": True,
                                               "before": snapshot, "after": None}),
                    )
                    await one(worker, pipe_pool)
                    st = (await client.get(f"{DOCS}/restore-jobs/{job}", headers={"X-Actor": "admin"})).json()
                    assert (st["state"], st["result_code"], st["kind"]) == ("skipped", "SKIP:STATE_CHANGED", "approve")
                    row = await owner.fetchrow("SELECT current_version_id, security_level, allowed_depts FROM document"
                                               " WHERE doc_id = $1", did)
                    assert (row["current_version_id"], row["security_level"], list(row["allowed_depts"])) == (
                        cur, "B", ["FIN", "HR"])
                    assert await count("SELECT version_status FROM document_version WHERE version_id = $1", pend) == "pending_review"
                    assert await reads(did, "hr_emp") == (200, False, True, False)

                    # 열람 값을 대기 판 범위로 맞춘 뒤 승인(409 를 받은 검수자가 할 일) → done, FIN 새 판 · HR 못 봄
                    assert conflict(await approve("SCP-FIT-001"))
                    r_fit = await client.patch(f"{DOCS}/SCP-FIT-001/acl", headers={"X-Actor": "admin"},
                                               json={"security_level": "B", "allowed_depts": ["FIN"]})
                    assert r_fit.status_code == 200
                    assert r_fit.json()["pending"]["can_approve"] is True
                    res = await approve("SCP-FIT-001")
                    assert res.status_code == 202
                    assert await outcome(res) == ("done", None)
                    assert await reads("SCP-FIT-001", "fin_emp") == (200, True, False, True)
                    assert (await reads("SCP-FIT-001", "hr_emp"))[1:] == (False, False, False)

    asyncio.run(run())
