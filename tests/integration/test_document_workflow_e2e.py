"""문서 작성 · 검수 워크플로우 정책화 실권한 PG 17 + RustFS 통합 E2E(계획서 v0.3 §5.3)."""
import asyncio
import hashlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
from fakes import real_tokenizer_path
from fastapi import Request
from integration_common import apply_increment
from test_api_documents_admin import ADMIN_UID, DOCS, EMP_UID, _as, _ctx, _make_app, _seed_users
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool
from test_ingest_reservation_recovery import age, job as make_recovery_job, put as put_recovery, reserve as reserve_recovery, rustfs
from test_pipeline_management import (
    current_chunks,
    enqueue,
    history_chunks,
    one,
    outcome,
    prepare,
    versions,
)
from test_pipeline_worker import CountingEmbedder, doc as make_doc

from rag_pipeline import ingestion, main as pipe_main, worker
from rag_pipeline.config import Config as PipeConfig
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.storage import S3OriginalStore
from rag_shared.auth_context import get_auth_context
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings import DEFAULTS
from rag_shared.workflow_policy import DEFAULT_WORKFLOW_POLICY, DocumentWorkflowPolicy

UPLOAD = "/admin/v1/ingestion/uploads"
DESIGNATED_UID = uuid.UUID("00000000-0000-4000-8000-000000000077")
REJECT_ONLY_UID = uuid.UUID("00000000-0000-4000-8000-000000000078")


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


def _md(
    doc_id: str,
    *,
    title: str = "온보딩 가이드",
    doc_type: str = "ojt_guide",
    dept: str = "FIN",
    allowed: str = "ALL_EMP",
    level: str = "C",
    start: str = "2026-12-10",
    body: str = "## 제1조 (안내)\n업무 절차를 안내합니다.\n",
) -> str:
    return (
        f'---\ndoc_id: {doc_id}\ntitle: "{title}"\ndoc_type: {doc_type}\nsource_tier: 1\n'
        f'knowledge_pack: it_service\ndept_owner: {dept}\nallowed_depts: [{allowed}]\n'
        f'security_level: {level}\neffective_from: "{start}"\n---\n# {title}\n\n{body}'
    )


def _make_pipe_app(pool, s3, raw_bucket: str, contexts: dict, policy: DocumentWorkflowPolicy | None = None):
    app = pipe_main.create_app(workflow_policy=policy)
    app.state.cfg = PipeConfig(database_url="postgresql://unused", raw_bucket=raw_bucket)
    app.state.pool = pool
    app.state.original_store = S3OriginalStore(s3, raw_bucket)
    app.state.intake = PgIntake(pool)
    app.state.lookup_doc = ingestion.pg_lookup(pool)
    app.state.settings_snapshot = SimpleNamespace(
        active_pack="it_service",
        departments={"FIN": True, "HR": True, "ENG": True, "LGL": True, "COMMON": True},
        document_workflow_policy=DEFAULT_WORKFLOW_POLICY,  # 손으로 만든 스냅샷: 정책 키는 기본값
        input_pii_policy=DEFAULTS["input_pii_policy"],
    )

    async def auth(request: Request):
        return contexts[request.headers.get("x-actor", "admin")]

    app.dependency_overrides[get_auth_context] = auth
    return app


async def _prepare_both(owner):
    await prepare(owner)
    await apply_increment(owner, "20261209_01_review_task_update_grant")
    await apply_increment(owner, "20261209_02_pipeline_job_result_select_grant")
    await _seed_users(owner)
    await owner.execute(
        "INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, role, status, approved_at)"
        " VALUES ($1, 'wf_emp_fin', '최재무', 'FIN', 'FIN', 'employee', 'active', NOW()),"
        "        ($2, 'wf_desig_eng', '한검수', 'ENG', 'ENG', 'employee', 'active', NOW()),"
        "        ($3, 'wf_reject_eng', '윤반려', 'ENG', 'ENG', 'employee', 'active', NOW())"
        " ON CONFLICT (user_id) DO NOTHING",
        EMP_UID,
        DESIGNATED_UID,
        REJECT_ONLY_UID,
    )


def test_workflow_employee_manager_admin_e2e(tokenizer):
    """EMPLOYEE 업로드→폴링/SSE→pending_review 격리→409→DEPT_MANAGER 승인→published,
    DEPT_MANAGER 자가승인 403·자가반려 200·ADMIN 승인, ADMIN 즉시 게시."""

    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe_pool, role_pool(db, "rag_app") as app_pool:
            owner = db.owner
            await _prepare_both(owner)
            contexts = {
                "admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"),
                "fin_mgr": _ctx(FIN, "DEPT_MANAGER", "FIN"),
                "hr_mgr": _ctx(HR, "DEPT_MANAGER", "HR"),
                "fin_emp": _ctx(EMP_UID, "EMPLOYEE", "FIN"),
                "fin_newhire": _ctx(EMP_UID, "NEW_HIRE", "FIN"),
            }
            pipe_app = _make_pipe_app(pipe_pool, s3, raw, contexts)
            api_app = _make_app(app_pool)
            api_app.dependency_overrides[get_auth_context] = pipe_app.dependency_overrides[get_auth_context]
            w = worker.Worker(pipe_pool, S3OriginalStore(s3, raw), CountingEmbedder(), tokenizer)

            async with http(pipe_app) as pclient, http(api_app) as aclient:
                # 1. EMPLOYEE blocked on official_policy, A, D(PUBLIC), other dept
                for bad_md in (
                    _md("IT-FIN-911", doc_type="official_policy"),
                    _md("IT-FIN-911", level="A", allowed="FIN"),
                    _md("IT-FIN-911", level="D", allowed="PUBLIC"),
                    _md("IT-HR-911", dept="HR"),
                ):
                    r = await pclient.post(
                        UPLOAD,
                        data={"mode": "new"},
                        files={"file": ("doc.md", bad_md.encode(), "text/markdown")},
                        headers=_as("fin_emp"),
                    )
                    assert (r.status_code, r.json()["error"]["code"]) == (403, "ROLE_REQUIRED"), r.text

                # 2. EMPLOYEE uploads own-dept ojt_guide(C) -> 202 -> GET status & SSE 200 (P2-1)
                ojt = _md("IT-FIN-912", title="재무 온보딩", doc_type="ojt_guide", dept="FIN", allowed="ALL_EMP", level="C")
                up = await pclient.post(
                    UPLOAD,
                    data={"mode": "new"},
                    files={"file": ("ojt.md", ojt.encode(), "text/markdown")},
                    headers=_as("fin_emp"),
                )
                assert up.status_code == 202, up.text
                job_id = up.json()["job_id"]
                st = await pclient.get(f"{UPLOAD}/{job_id}", headers=_as("fin_emp"))
                assert st.status_code == 200 and st.json()["status"] == "accepted"

                await one(w, pipe_pool)
                st2 = await pclient.get(f"{UPLOAD}/{job_id}", headers=_as("fin_emp"))
                assert st2.status_code == 200 and st2.json()["status"] == "pending_review"
                sse = await pclient.get(f"{UPLOAD}/{job_id}/events", headers=_as("fin_emp"))
                assert sse.status_code == 200 and "pending_review" in sse.text

                # Verify chunk_history isolation (0 chunks in chunk table) and manual_review flags
                doc_row = await owner.fetchrow("SELECT * FROM document WHERE doc_id='IT-FIN-912'")
                assert doc_row["current_version_id"] is None
                assert doc_row["classification_method"] == "manual_frontmatter"
                assert doc_row["is_admin_review_needed"] is True and doc_row["review_reason"] == "manual_review"
                vers = await versions(owner, "IT-FIN-912")
                vid = vers["v1.0"]["version_id"]
                assert not await current_chunks(owner, vid, "IT-FIN-912")
                assert await history_chunks(owner, vid, "IT-FIN-912")

                # 3. Duplicate upload while pending_review exists -> 409 CONFLICT
                ojt_v2 = _md("IT-FIN-912", title="재무 온보딩 v2", body="## 제1조\n두 번째 수정본.\n")
                dup = await pclient.post(
                    UPLOAD,
                    data={"mode": "new_version", "doc_id": "IT-FIN-912"},
                    files={"file": ("ojt2.md", ojt_v2.encode(), "text/markdown")},
                    headers=_as("fin_emp"),
                )
                assert (dup.status_code, dup.json()["error"]["code"]) == (409, "CONFLICT")

                # 4. Own DEPT_MANAGER sees review list (can_approve=True), Diff 200, Approve 202 -> Worker publishes
                lst = await aclient.get(DOCS, params={"view": "review"}, headers=_as("fin_mgr"))
                assert lst.status_code == 200
                item = next(d for d in lst.json()["documents"] if d["doc_id"] == "IT-FIN-912")
                assert item["pending"]["review_reason"] == "manual_review"
                assert item["pending"]["can_approve"] is True and item["pending"]["can_reject"] is True

                diff = await aclient.get(f"{DOCS}/IT-FIN-912/versions/{vid}/diff", headers=_as("fin_mgr"))
                assert diff.status_code == 200 and diff.json()["frontmatter"]["review_reason"] == "manual_review"
                app_res = await aclient.post(f"{DOCS}/IT-FIN-912/versions/{vid}/approve", headers=_as("fin_mgr"))
                assert app_res.status_code == 202
                await one(w, pipe_pool)

                doc_after = await owner.fetchrow("SELECT * FROM document WHERE doc_id='IT-FIN-912'")
                assert doc_after["current_version_id"] == vid
                assert doc_after["is_admin_review_needed"] is False and doc_after["review_reason"] is None
                assert await current_chunks(owner, vid, "IT-FIN-912")
                assert not await history_chunks(owner, vid, "IT-FIN-912")

                # 5. DEPT_MANAGER official_policy upload -> pending_review -> self-approve 403 (can_approve=False) -> self-reject 200
                pol_md = _md("IT-HR-913", title="인사 공식 사규", doc_type="official_policy", dept="HR", allowed="ALL_EMP", level="C")
                up_mgr = await pclient.post(
                    UPLOAD,
                    data={"mode": "new"},
                    files={"file": ("pol.md", pol_md.encode(), "text/markdown")},
                    headers=_as("hr_mgr"),
                )
                assert up_mgr.status_code == 202
                await one(w, pipe_pool)
                hr_vers = await versions(owner, "IT-HR-913")
                hr_vid = hr_vers["v1.0"]["version_id"]

                det = await aclient.get(f"{DOCS}/IT-HR-913", headers=_as("hr_mgr"))
                assert det.status_code == 200
                assert det.json()["pending"]["can_approve"] is False and det.json()["pending"]["can_reject"] is True
                self_app = await aclient.post(f"{DOCS}/IT-HR-913/versions/{hr_vid}/approve", headers=_as("hr_mgr"))
                assert (self_app.status_code, self_app.json()["error"]["code"]) == (403, "ROLE_REQUIRED")

                # Self-reject succeeds (withdrawal, block_self_reject_roles=[])
                self_rej = await aclient.post(
                    f"{DOCS}/IT-HR-913/versions/{hr_vid}/reject",
                    json={"reason": "오타 수정 후 재등록"},
                    headers=_as("hr_mgr"),
                )
                assert self_rej.status_code == 200 and self_rej.json()["state"] == "draft"

                # Re-upload -> ADMIN approves -> published
                pol_md2 = _md("IT-HR-913", title="인사 공식 사규", doc_type="official_policy", dept="HR", allowed="ALL_EMP", level="C",
                              body="## 제1조\n수정된 공식 사규입니다.\n")
                up_mgr2 = await pclient.post(
                    UPLOAD,
                    data={"mode": "new_version", "doc_id": "IT-HR-913"},
                    files={"file": ("pol2.md", pol_md2.encode(), "text/markdown")},
                    headers=_as("hr_mgr"),
                )
                assert up_mgr2.status_code == 202
                await one(w, pipe_pool)
                hr_vid2 = (await versions(owner, "IT-HR-913"))["v1.1"]["version_id"]
                adm_app = await aclient.post(f"{DOCS}/IT-HR-913/versions/{hr_vid2}/approve", headers=_as("admin"))
                assert adm_app.status_code == 202
                await one(w, pipe_pool)
                assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id='IT-HR-913'") == hr_vid2

                # 6. P1-2: EMPLOYEE trying to downgrade published official_policy -> ojt_guide is blocked 403
                bad_rev = _md("IT-HR-913", title="변조", doc_type="ojt_guide", dept="HR", allowed="ALL_EMP", level="C")
                contexts["hr_emp"] = _ctx(EMP_UID, "EMPLOYEE", "HR")
                down = await pclient.post(
                    UPLOAD,
                    data={"mode": "new_version", "doc_id": "IT-HR-913"},
                    files={"file": ("bad.md", bad_rev.encode(), "text/markdown")},
                    headers=_as("hr_emp"),
                )
                assert (down.status_code, down.json()["error"]["code"]) == (403, "ROLE_REQUIRED")

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_designated_reviewer_security_boundaries_and_double_doc_type(tokenizer):
    """P1-1 전수 검증(지정 검수자 단독 계정 view/비검수/반려이력/A급 은닉/복원작업 격리) + P1-2 이중 doc_type 승인 차단."""

    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe_pool, role_pool(db, "rag_app") as app_pool:
            owner = db.owner
            await _prepare_both(owner)

            raw_policy = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
            raw_policy["review"]["designated_reviewers"] = [
                {
                    "user_id": str(DESIGNATED_UID),
                    "dept_codes": ["*"],
                    "doc_types": ["ojt_guide"],
                    "can_approve": True,
                    "can_reject": True,
                },
                {
                    "user_id": str(REJECT_ONLY_UID),
                    "dept_codes": ["ENG"],
                    "doc_types": ["ojt_guide"],
                    "can_approve": False,
                    "can_reject": True,
                },
            ]
            policy = DocumentWorkflowPolicy.model_validate(raw_policy)
            contexts = {
                "admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"),
                "eng_emp": _ctx(EMP_UID, "EMPLOYEE", "ENG"),
                "designated": _ctx(DESIGNATED_UID, "EMPLOYEE", "ENG"),
                "reject_only": _ctx(REJECT_ONLY_UID, "EMPLOYEE", "ENG"),
            }
            pipe_app = _make_pipe_app(pipe_pool, s3, raw, contexts, policy=policy)
            api_app = _make_app(app_pool)
            api_app.state.workflow_policy = policy
            api_app.dependency_overrides[get_auth_context] = pipe_app.dependency_overrides[get_auth_context]
            w = worker.Worker(pipe_pool, S3OriginalStore(s3, raw), CountingEmbedder(), tokenizer, workflow_policy=policy)

            async with http(pipe_app) as pclient, http(api_app) as aclient:
                # Doc 1: ENG ojt_guide(C) with pending_review (+ a rejected version to verify can_view_rejection=False)
                d1 = _md("IT-ENG-921", title="개발 OJT", doc_type="ojt_guide", dept="ENG", allowed="ALL_EMP", level="C")
                assert (await pclient.post(UPLOAD, data={"mode": "new"}, files={"file": ("d1.md", d1.encode(), "text/markdown")},
                                           headers=_as("eng_emp"))).status_code == 202
                await one(w, pipe_pool)
                v1 = (await versions(owner, "IT-ENG-921"))["v1.0"]["version_id"]
                assert (await aclient.post(f"{DOCS}/IT-ENG-921/versions/{v1}/reject", json={"reason": "1차 반려"},
                                           headers=_as("admin"))).status_code == 200
                d1_v2 = _md("IT-ENG-921", title="개발 OJT", doc_type="ojt_guide", dept="ENG", allowed="ALL_EMP", level="C",
                            body="## 제1조\n2차 보완본.\n")
                assert (await pclient.post(UPLOAD, data={"mode": "new_version", "doc_id": "IT-ENG-921"},
                                           files={"file": ("d1v2.md", d1_v2.encode(), "text/markdown")},
                                           headers=_as("eng_emp"))).status_code == 202
                await one(w, pipe_pool)
                v2 = (await versions(owner, "IT-ENG-921"))["v1.1"]["version_id"]

                # Doc 2: ENG ojt_guide(C) published (NO pending_review) -> must be 404 for designated-only
                d2 = _md("IT-ENG-922", title="게시된 OJT", doc_type="ojt_guide", dept="ENG", allowed="ALL_EMP", level="C")
                assert (await pclient.post(UPLOAD, data={"mode": "new"}, files={"file": ("d2.md", d2.encode(), "text/markdown")},
                                           headers=_as("admin"))).status_code == 202
                await one(w, pipe_pool)
                d2_v2 = _md("IT-ENG-922", title="게시된 OJT v2", doc_type="ojt_guide", dept="ENG", allowed="ALL_EMP", level="C",
                            body="## 제1조\n개정.\n")
                assert (await pclient.post(UPLOAD, data={"mode": "new_version", "doc_id": "IT-ENG-922"},
                                           files={"file": ("d2v2.md", d2_v2.encode(), "text/markdown")},
                                           headers=_as("admin"))).status_code == 202
                await one(w, pipe_pool)
                d2_v1_id = (await versions(owner, "IT-ENG-922"))["v1.0"]["version_id"]
                d2_v2_id = (await versions(owner, "IT-ENG-922"))["v1.1"]["version_id"]
                # Doc 3: Outside grade-A ojt_guide (dept_owner=LGL, allowed_depts=[LGL]) with pending_review
                # (Upload & process BEFORE queuing rollback job so FIFO worker processes IT-LGL-923 first!)
                d3 = _md("IT-LGL-923", title="법무 기밀 OJT", doc_type="ojt_guide", dept="LGL", allowed="LGL", level="A")
                contexts["lgl_mgr"] = _ctx(HR, "DEPT_MANAGER", "LGL")
                assert (await pclient.post(UPLOAD, data={"mode": "new"}, files={"file": ("d3.md", d3.encode(), "text/markdown")},
                                           headers=_as("lgl_mgr"))).status_code == 202
                await one(w, pipe_pool)
                v3 = (await versions(owner, "IT-LGL-923"))["v1.0"]["version_id"]

                rb_res = await aclient.post(
                    f"{DOCS}/IT-ENG-922/rollback",
                    json={"current_version_id": str(d2_v2_id)},
                    headers=_as("admin"),
                )
                assert rb_res.status_code == 202
                rollback_job_id = rb_res.json()["job_id"]

                # (ii) view != "review" -> 403
                for bad_view in ("all", "draft", "expiring", "unverified"):
                    r = await aclient.get(DOCS, params={"view": bad_view}, headers=_as("designated"))
                    assert (r.status_code, r.json()["error"]["code"]) == (403, "ROLE_REQUIRED"), bad_view

                # (i) & (v) view=review lists IT-ENG-921 ONLY (excludes IT-ENG-922 no-pending AND IT-LGL-923 outside A-grade!)
                lst = await aclient.get(DOCS, params={"view": "review"}, headers=_as("designated"))
                assert lst.status_code == 200
                assert [d["doc_id"] for d in lst.json()["documents"]] == ["IT-ENG-921"]

                # (iii) non-pending doc detail -> 404
                assert (await aclient.get(f"{DOCS}/IT-ENG-922", headers=_as("designated"))).status_code == 404

                # (iv) detail of IT-ENG-921 hides rejection history (can_view_rejection=False)
                det = await aclient.get(f"{DOCS}/IT-ENG-921", headers=_as("designated"))
                assert det.status_code == 200
                rej_ver = next(v for v in det.json()["versions"] if v["version_status"] == "rejected")
                assert rej_ver["rejection"] is None

                # (v) Outside A-grade doc detail / diff / approve / reject -> ALL 404 + acl_denied
                before_denied = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='acl_denied'")
                assert (await aclient.get(f"{DOCS}/IT-LGL-923", headers=_as("designated"))).status_code == 404
                assert (await aclient.get(f"{DOCS}/IT-LGL-923/versions/{v3}/diff", headers=_as("designated"))).status_code == 404
                assert (await aclient.post(f"{DOCS}/IT-LGL-923/versions/{v3}/approve", headers=_as("designated"))).status_code == 404
                assert (await aclient.post(f"{DOCS}/IT-LGL-923/versions/{v3}/reject", json={"reason": "차단"},
                                           headers=_as("designated"))).status_code == 404
                from rag_api.documents.service import drain
                await drain()
                after_denied = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action='acl_denied'")
                assert after_denied >= before_denied + 4

                # (vi) ADMIN's rollback restore job -> 404 for designated reviewer
                assert (await aclient.get(f"{DOCS}/restore-jobs/{rollback_job_id}", headers=_as("designated"))).status_code == 404

                # (i) Designated reviewer Diff -> Approve -> GET restore-job 200; reject-only reviewer gets 404 on restore-job!
                assert (await aclient.get(f"{DOCS}/IT-ENG-921/versions/{v2}/diff", headers=_as("designated"))).status_code == 200
                app_res = await aclient.post(f"{DOCS}/IT-ENG-921/versions/{v2}/approve", headers=_as("designated"))
                assert app_res.status_code == 202
                approve_job_id = app_res.json()["job_id"]
                assert (await aclient.get(f"{DOCS}/restore-jobs/{approve_job_id}", headers=_as("designated"))).status_code == 200
                assert (await aclient.get(f"{DOCS}/restore-jobs/{approve_job_id}", headers=_as("reject_only"))).status_code == 404

                # P1-2 double doc_type check: DB doc_type=ojt_guide but pending header doc_type=official_policy -> 403 for designated
                tampered_head = _md("IT-ENG-924", title="승격 시도", doc_type="official_policy", dept="ENG", allowed="ALL_EMP", level="C")
                await owner.execute(
                    "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner,"
                    " security_level, allowed_depts, is_admin_review_needed, review_reason)"
                    " VALUES ('IT-ENG-924', '승격 시도', 'ojt_guide', 1, 'it_service', 'ENG', 'C', ARRAY['ALL_EMP'], TRUE, 'manual_review')"
                )
                tampered_vid = await owner.fetchval(
                    "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from)"
                    " VALUES ('IT-ENG-924', 'v1.0', $1, $2, 'pending_review', DATE '2026-12-10') RETURNING version_id",
                    tampered_head,
                    "c" * 64,
                )
                r_diff = await aclient.get(f"{DOCS}/IT-ENG-924/versions/{tampered_vid}/diff", headers=_as("designated"))
                r_app = await aclient.post(f"{DOCS}/IT-ENG-924/versions/{tampered_vid}/approve", headers=_as("designated"))
                r_rej = await aclient.post(f"{DOCS}/IT-ENG-924/versions/{tampered_vid}/reject", json={"reason": "차단"},
                                           headers=_as("designated"))
                assert (r_diff.status_code, r_diff.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
                assert (r_app.status_code, r_app.json()["error"]["code"]) == (403, "ROLE_REQUIRED")
                assert (r_rej.status_code, r_rej.json()["error"]["code"]) == (403, "ROLE_REQUIRED")

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_reconcile_requires_review_and_worker_pending_race_and_dept_owner_guard(tokenizer):
    """reconcile 복구 시 requires_review=True 유지 + 워커 FOR UPDATE 경합 DATA:PENDING_REVIEW_EXISTS + 수동 pending DATA:DEPT_OWNER_CHANGED."""

    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe_pool:
            owner = db.owner
            await _prepare_both(owner)
            # Pre-Stage-2 v2.2 guard only allows via='upload'; widen in this isolated test DB so real reconcile_reservations runs.
            guard_def = await owner.fetchval(
                "SELECT pg_get_functiondef('public.fn_guard_pipeline_intake_link()'::regprocedure)"
                " WHERE to_regprocedure('public.fn_guard_pipeline_intake_link()') IS NOT NULL"
            )
            if guard_def and "i.via = 'upload'" in guard_def:
                await owner.execute(guard_def.replace("i.via = 'upload'", "i.via IN ('upload', 'reconcile')"))
            intake = PgIntake(pipe_pool)
            w = worker.Worker(pipe_pool, S3OriginalStore(s3, raw), CountingEmbedder(), tokenizer)

            # 1. Reconcile recovery propagates reservation_requires_review=True -> worker stages pending_review
            body1 = _md("IT-FIN-931", title="복구 가이드", doc_type="ojt_guide", dept="FIN", allowed="ALL_EMP", level="C").encode()
            j1 = Job(str(uuid.uuid4()), str(FIN), "IT-FIN-931", f"s3://{raw}/IT-FIN-931.md", None,
                     hashlib.sha256(body1).hexdigest(), str(uuid.uuid4()), trace_id="adm-reconcile", requires_review=True)
            async with intake.upload_session(j1.job_id) as session:
                await session.reserve(
                    j1.job_id, j1.doc_id, uploader=j1.uploader, new_doc=True, trace_id=j1.trace_id,
                    reservation=Reservation(j1.intake_id, "ojt_guide", j1.warnings, requires_review=True),
                )
                await session.prepare_put(j1.job_id, j1.sha256, len(body1))
            await asyncio.to_thread(
                s3.put_object,
                Bucket=raw,
                Key="IT-FIN-931.md",
                Body=body1,
                Metadata={"intake_id": j1.intake_id, "uploaded_by": j1.uploader},
            )
            await age(owner, j1, started=True)
            await reconcile_reservations(pipe_pool, S3OriginalStore(s3, raw))
            assert await owner.fetchval("SELECT requires_review FROM document_intake WHERE intake_id=$1", UUID(j1.intake_id)) is True
            await one(w, pipe_pool)
            r1 = await outcome(owner, UUID(j1.job_id))
            assert r1["outcome"] == "done"
            assert await owner.fetchval("SELECT version_status FROM document_version WHERE version_id=$1", r1["version_id"]) == "pending_review"
            assert await owner.fetchval("SELECT review_reason FROM document WHERE doc_id='IT-FIN-931'") == "manual_review"

            # 2. Worker FOR UPDATE race: second manual requires_review=True job -> DATA:PENDING_REVIEW_EXISTS, first preserved
            body2 = _md("IT-FIN-931", title="경합 가이드", doc_type="ojt_guide", dept="FIN", allowed="ALL_EMP", level="C",
                        body="## 제1조\n경합 두 번째.\n").encode()
            j2 = Job(str(uuid.uuid4()), str(FIN), "IT-FIN-931", f"s3://{raw}/IT-FIN-931.md", None,
                     hashlib.sha256(body2).hexdigest(), str(uuid.uuid4()), trace_id="adm-race", requires_review=True)
            async with intake.upload_session(j2.job_id) as session:
                await session.reserve(
                    j2.job_id, j2.doc_id, uploader=j2.uploader, new_doc=False, trace_id=j2.trace_id,
                    reservation=Reservation(j2.intake_id, "ojt_guide", [], requires_review=True),
                )
                await session.prepare_put(j2.job_id, j2.sha256, len(body2))
                res2 = await asyncio.to_thread(s3.put_object, Bucket=raw, Key="IT-FIN-931.md", Body=body2)
                j2.object_version = res2["VersionId"]
                await session.record_intake(j2, source_type="ojt_guide", detail={}, ip=None)
            await one(w, pipe_pool)
            r2 = await outcome(owner, UUID(j2.job_id))
            assert (r2["outcome"], r2["result_code"]) == ("failed", "DATA:PENDING_REVIEW_EXISTS")
            # First pending_review version MUST remain intact!
            assert await owner.fetchval("SELECT version_status FROM document_version WHERE version_id=$1", r1["version_id"]) == "pending_review"

            # 3. Manual pending_review with changed dept_owner -> DATA:DEPT_OWNER_CHANGED (worker.py:419 P2-2)
            body3 = _md("IT-FIN-931", title="부서 변경", doc_type="ojt_guide", dept="HR", allowed="ALL_EMP", level="C",
                        body="## 제1조\n소관 부서 변경 시도.\n").encode()
            j3 = Job(str(uuid.uuid4()), str(FIN), "IT-FIN-931", f"s3://{raw}/IT-FIN-931.md", None,
                     hashlib.sha256(body3).hexdigest(), str(uuid.uuid4()), trace_id="adm-owner", requires_review=True)
            async with intake.upload_session(j3.job_id) as session:
                await session.reserve(
                    j3.job_id, j3.doc_id, uploader=j3.uploader, new_doc=False, trace_id=j3.trace_id,
                    reservation=Reservation(j3.intake_id, "ojt_guide", [], requires_review=True),
                )
                await session.prepare_put(j3.job_id, j3.sha256, len(body3))
                res3 = await asyncio.to_thread(s3.put_object, Bucket=raw, Key="IT-FIN-931.md", Body=body3)
                j3.object_version = res3["VersionId"]
                await session.record_intake(j3, source_type="ojt_guide", detail={}, ip=None)
            await one(w, pipe_pool)
            r3 = await outcome(owner, UUID(j3.job_id))
            assert (r3["outcome"], r3["result_code"]) == ("failed", "DATA:DEPT_OWNER_CHANGED")

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_dept_manager_with_cross_dept_designated_reviewer_cannot_manage_other_dept(tokenizer):
    """P1-1 회귀: 타 부서(ENG) 지정 검수자로 등재된 FIN DEPT_MANAGER는 ENG 비검수·관리 6종이 차단되고 pending_review 검수만 허용."""

    async def go(s3, raw):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pipe_pool, role_pool(db, "rag_app") as app_pool:
            owner = db.owner
            await _prepare_both(owner)

            raw_policy = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
            raw_policy["review"]["designated_reviewers"] = [
                {
                    "user_id": str(FIN),
                    "dept_codes": ["ENG"],
                    "doc_types": ["ojt_guide"],
                    "can_approve": True,
                    "can_reject": True,
                }
            ]
            policy = DocumentWorkflowPolicy.model_validate(raw_policy)
            contexts = {
                "admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"),
                "fin_mgr": _ctx(FIN, "DEPT_MANAGER", "FIN"),
                "eng_emp": _ctx(EMP_UID, "EMPLOYEE", "ENG"),
            }
            pipe_app = _make_pipe_app(pipe_pool, s3, raw, contexts, policy=policy)
            api_app = _make_app(app_pool)
            api_app.state.workflow_policy = policy
            api_app.dependency_overrides[get_auth_context] = pipe_app.dependency_overrides[get_auth_context]
            w = worker.Worker(pipe_pool, S3OriginalStore(s3, raw), CountingEmbedder(), tokenizer, workflow_policy=policy)

            async with http(pipe_app) as pclient, http(api_app) as aclient:
                # 1. ENG published B-grade ojt_guide (no pending_review) + ENG draft ojt_guide (rejected, no pending_review)
                pub_md = _md("IT-ENG-941", title="개발 게시 OJT", doc_type="ojt_guide", dept="ENG", allowed="ENG", level="B")
                assert (await pclient.post(UPLOAD, data={"mode": "new"}, files={"file": ("p.md", pub_md.encode(), "text/markdown")},
                                           headers=_as("admin"))).status_code == 202
                await one(w, pipe_pool)

                draft_md = _md("IT-ENG-942", title="개발 초안 OJT", doc_type="ojt_guide", dept="ENG", allowed="ALL_EMP", level="C")
                assert (await pclient.post(UPLOAD, data={"mode": "new"}, files={"file": ("d.md", draft_md.encode(), "text/markdown")},
                                           headers=_as("eng_emp"))).status_code == 202
                await one(w, pipe_pool)
                v_draft = (await versions(owner, "IT-ENG-942"))["v1.0"]["version_id"]
                assert (await aclient.post(f"{DOCS}/IT-ENG-942/versions/{v_draft}/reject", json={"reason": "초안 반려"},
                                           headers=_as("admin"))).status_code == 200

                # FIN DEPT_MANAGER MUST NOT see ENG non-pending docs in view=all/draft/review or detail, nor mutate them
                for view_name in ("all", "draft", "review", "expiring", "unverified"):
                    lst = await aclient.get(DOCS, params={"view": view_name}, headers=_as("fin_mgr"))
                    assert lst.status_code == 200
                    ids = {d["doc_id"] for d in lst.json()["documents"]}
                    assert "IT-ENG-941" not in ids and "IT-ENG-942" not in ids, view_name

                assert (await aclient.get(f"{DOCS}/IT-ENG-941", headers=_as("fin_mgr"))).status_code == 404
                assert (await aclient.get(f"{DOCS}/IT-ENG-942", headers=_as("fin_mgr"))).status_code == 404

                # All 6 DocManager mutation routes MUST return 404 for cross-dept designated manager
                assert (await aclient.post(f"{DOCS}/IT-ENG-941/unpublish", json={"reason": "차단"}, headers=_as("fin_mgr"))).status_code == 404
                assert (await aclient.post(f"{DOCS}/IT-ENG-941/expire", json={"reason": "차단"}, headers=_as("fin_mgr"))).status_code == 404
                assert (await aclient.post(f"{DOCS}/IT-ENG-941/extend", json={"effective_to": "2028-12-31"}, headers=_as("fin_mgr"))).status_code == 404
                assert (await aclient.post(f"{DOCS}/IT-ENG-941/verify", headers=_as("fin_mgr"))).status_code == 404
                assert (await aclient.put(f"{DOCS}/IT-ENG-941/discoverable", json={"is_discoverable": True}, headers=_as("fin_mgr"))).status_code == 404
                assert (await aclient.post(f"{DOCS}/IT-ENG-942/abandon", json={"reason": "차단"}, headers=_as("fin_mgr"))).status_code == 404

                # 2. Add a rejected version + a new pending_review version on IT-ENG-941
                rev_rej_md = _md("IT-ENG-941", title="개발 게시 OJT", doc_type="ojt_guide", dept="ENG", allowed="ENG", level="B",
                                 body="## 제1조\n반려될 1차 개정.\n")
                assert (await pclient.post(UPLOAD, data={"mode": "new_version", "doc_id": "IT-ENG-941"},
                                           files={"file": ("r1.md", rev_rej_md.encode(), "text/markdown")},
                                           headers=_as("eng_emp"))).status_code == 202
                await one(w, pipe_pool)
                v_rej = (await versions(owner, "IT-ENG-941"))["v1.1"]["version_id"]
                assert (await aclient.post(f"{DOCS}/IT-ENG-941/versions/{v_rej}/reject", json={"reason": "관리자 반려 사유"},
                                           headers=_as("admin"))).status_code == 200

                rev_ok_md = _md("IT-ENG-941", title="개발 게시 OJT", doc_type="ojt_guide", dept="ENG", allowed="ENG", level="B",
                                body="## 제1조\n승인될 2차 개정.\n")
                assert (await pclient.post(UPLOAD, data={"mode": "new_version", "doc_id": "IT-ENG-941"},
                                           files={"file": ("r2.md", rev_ok_md.encode(), "text/markdown")},
                                           headers=_as("eng_emp"))).status_code == 202
                await one(w, pipe_pool)
                v_pend = (await versions(owner, "IT-ENG-941"))["v1.2"]["version_id"]

                # Now view=review exposes IT-ENG-941, view=all STILL excludes it, management mutations STILL 404!
                rev_list = await aclient.get(DOCS, params={"view": "review"}, headers=_as("fin_mgr"))
                assert rev_list.status_code == 200
                assert [d["doc_id"] for d in rev_list.json()["documents"]] == ["IT-ENG-941"]

                all_list = await aclient.get(DOCS, params={"view": "all"}, headers=_as("fin_mgr"))
                assert all_list.status_code == 200
                assert "IT-ENG-941" not in {d["doc_id"] for d in all_list.json()["documents"]}

                assert (await aclient.post(f"{DOCS}/IT-ENG-941/unpublish", json={"reason": "여전히 차단"}, headers=_as("fin_mgr"))).status_code == 404

                # Detail hides rejection history from cross-dept designated manager (can_view_rejection = own dept or ADMIN only)
                det = await aclient.get(f"{DOCS}/IT-ENG-941", headers=_as("fin_mgr"))
                assert det.status_code == 200
                rej_item = next(v for v in det.json()["versions"] if v["version_status"] == "rejected")
                assert rej_item["rejection"] is None

                # Diff & approve succeed as cross-dept designated reviewer!
                assert (await aclient.get(f"{DOCS}/IT-ENG-941/versions/{v_pend}/diff", headers=_as("fin_mgr"))).status_code == 200
                app_res = await aclient.post(f"{DOCS}/IT-ENG-941/versions/{v_pend}/approve", headers=_as("fin_mgr"))
                assert app_res.status_code == 202
                await one(w, pipe_pool)
                assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id='IT-ENG-941'") == v_pend

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
