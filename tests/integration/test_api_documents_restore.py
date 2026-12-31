"""문서 관리 API PR 6(승인 · 되돌리기 · 되살리기 · 복원 결과 + 파이프라인 승인) 실제 계정 통합 시험(계획 §5 PR 6)."""
import asyncio
import hashlib
import json
import uuid
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import asyncpg
import pytest
from fakes import real_tokenizer_path
from integration_common import apply_increment
from test_api_documents_admin import (
    DOCS,
    _as,
    _assert_private_no_store,
    _insert_doc,
    _insert_ver,
    _make_app,
    _seed_users,
)
from test_api_rate_limits import FIN, http, isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import DOC, PURGE, archived_fixture, buckets, current_chunks, history_chunks, one, shift_to_middle
from storage_fakes import MemoryOriginalStore
from test_pipeline_worker import CountingEmbedder

from rag_api.audit import later
from rag_api.documents import admin as doc_admin
from rag_pipeline.chunk_history import reconcile_noncurrent_chunks
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.worker import Worker
from rag_shared import audit
from rag_shared.current_version import KST, today_kst
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.version_header import render_header


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


def _full_header(
    doc_id: str,
    *,
    title: str,
    doc_type: str = "official_policy",
    source_tier: int = 1,
    pack: str = "it_service",
    dept: str = "FIN",
    allowed: list[str] | None = None,
    level: str = "C",
    start: str = "2026-01-01",
    method: str = "auto_dict_rule",
    review_reason: str | None = "low_confidence",
    step_prev: list[str] | None = None,
    step_next: list[str] | None = None,
    required_form_id: str | None = None,
) -> str:
    return render_header(
        {
            "doc_id": doc_id,
            "title": title,
            "doc_type": doc_type,
            "source_tier": source_tier,
            "knowledge_pack": pack,
            "chapter_id": "ch02",
            "chapter_name": "운영·기준",
            "dept_owner": dept,
            "allowed_depts": allowed if allowed is not None else ["ALL_EMP"],
            "security_level": level,
            "effective_from": start,
            "source_org": None,
            "source_url": None,
            "classification_method": method,
            "confidence_score": 0.45,
            "review_reason": review_reason,
            "step_prev": step_prev or [],
            "step_next": step_next or [],
            "required_form_id": required_form_id,
        }
    )


async def _apply_pr6_increments(owner) -> None:
    await apply_increment(owner, "20261209_01_review_task_update_grant")
    await apply_increment(owner, "20261209_02_pipeline_job_result_select_grant")


# --- 1. 승인 끝까지(새 문서 · 개정 · A급 · 분기점검 유지 · 상태 변경 SKIP · 오류 코드 · 6.3 권한) -----------


def test_approve_e2e_new_revision_grade_a_quarterly_and_errors_as_real_roles(tokenizer, monkeypatch):
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            assert await apply_increment(owner, "20261209_02_pipeline_job_result_select_grant") is True
            assert await apply_increment(owner, "20261209_02_pipeline_job_result_select_grant") is False
            await _seed_users(owner)
            today = today_kst()
            now = datetime.now(KST)

            # 바뀐 업무 팩(ecommerce) 기준 concept_ids 재계산 검증용 개념 등록
            await owner.execute(
                "INSERT INTO ontology_concept (concept_id, canonical_term, description, knowledge_pack, security_level,"
                " allowed_depts, status, is_active)"
                " VALUES ('CON-PR6-ECOM', '이커머스정산키워드', '이커머스 전용 시험 용어', 'ecommerce', 'D', ARRAY['PUBLIC'], 'approved', TRUE),"
                "        ('CON-PR6-ITS', '아이티서비스전용어', 'IT서비스 전용 시험 용어', 'it_service', 'D', ARRAY['PUBLIC'], 'approved', TRUE)"
                " ON CONFLICT (concept_id) DO NOTHING"
            )

            async with role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_pipeline", max_size=2) as pipe_pool:
                assert await app_pool.fetchval("SELECT session_user") == "rag_app"
                assert await pipe_pool.fetchval("SELECT session_user") == "rag_pipeline"

                # rag_app 은 pipeline_job_result 쓰기 불가(42501)
                with pytest.raises(asyncpg.InsufficientPrivilegeError) as exc:
                    await app_pool.execute(
                        "INSERT INTO pipeline_job_result (job_id, job_type, doc_lineage_key, outcome)"
                        " VALUES ($1, 'restore', 'X', 'done')",
                        uuid.uuid4(),
                    )
                assert exc.value.sqlstate == "42501"

                # 1A. 새 문서 첫 판 승인(review_new → published), target effective_to 보존, ecommerce 팩 개념 재계산
                await _insert_doc(
                    owner, "APR-NEW-001", "임시 제목", doc_type="official_policy", pack="it_service",
                    dept="FIN", level="C", allowed=["ALL_EMP"], review_needed=True, review_reason="low_confidence",
                )
                await _insert_doc(owner, "APR-TGT-001", "후속 절차 문서", dept="FIN", level="C", allowed=["ALL_EMP"])
                new_end = today + timedelta(days=90)
                v_new = await _insert_ver(
                    owner, "APR-NEW-001", "v1.0", "pending_review",
                    head=_full_header(
                        "APR-NEW-001", title="새 OJT 승인 문서", doc_type="ojt_guide", source_tier=2,
                        pack="ecommerce", dept="FIN", allowed=["ALL_EMP"], level="C",
                        start=today.isoformat(), method="auto_dict_rule",
                        step_next=["APR-TGT-001"], required_form_id="FORM-PR6-01",
                    ),
                    body="# 새 OJT 승인 문서\n이커머스정산키워드 와 아이티서비스전용어 가 모두 든 본문입니다.\n",
                    start=today, end=new_end, created_at=now - timedelta(hours=1), chunk_table="chunk_history",
                )
                await owner.execute(
                    "UPDATE document_version SET sync_quarter = '2026-Q4' WHERE version_id = $1", v_new
                )
                classify_task = await owner.fetchval(
                    "SELECT task_id FROM review_task WHERE task_type = 'doc_classify' AND target_id = $1 AND status = 'pending'", str(v_new),
                )

                # 1B. 개정 판 승인(이전 현행 archived + effective_from - 1일, 대상 effective_to 보존,
                #     버림 해제, 열람 값·소관 부서 유지, 분기 점검 유지)
                await _insert_doc(
                    owner, "APR-REV-001", "구 제목", doc_type="official_policy", pack="it_service",
                    dept="FIN", level="B", allowed=["FIN"], discoverable=True,
                    review_needed=True, review_reason="low_confidence", abandoned=True,
                )
                v_rev_cur = await _insert_ver(
                    owner, "APR-REV-001", "v1.0", "active",
                    head=_full_header("APR-REV-001", title="구 제목", dept="FIN", allowed=["FIN"], level="B"),
                    body="# 구 본문\n기존 내용\n", start=date(2026, 1, 1), current=True, chunk_table="chunk",
                )
                await owner.execute(
                    "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key,"
                    " object_name, source_doc_id, evidence_version_id, security_level, allowed_depts,"
                    " source_type, status, is_active)"
                    " VALUES ('precedes', 'APR-REV-001', '구 제목', 'APR-TGT-001', '후속 절차 문서',"
                    "         'APR-REV-001', $1, 'B', ARRAY['FIN'], 'rule', 'approved', TRUE)",
                    v_rev_cur,
                )
                await owner.execute(
                    "INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, status)"
                    " VALUES ('quarterly_overdue', 'document', 'APR-REV-001', 'FIN', 'pending')"
                )
                rev_start = date(2027, 2, 1)
                rev_end = date(2028, 12, 31)
                v_rev_pend = await _insert_ver(
                    owner, "APR-REV-001", "v1.1", "pending_review",
                    head=_full_header(
                        "APR-REV-001", title="개정 제목", doc_type="standard_template", source_tier=2,
                        pack="ecommerce", dept="HR", allowed=["ALL_EMP"], level="C",
                        start=rev_start.isoformat(), method="auto_dict_rule",
                        step_next=["APR-TGT-001"],
                    ),
                    body="# 개정 본문\n이커머스정산키워드 개정 내용입니다.\n",
                    start=rev_start, end=rev_end, created_at=now - timedelta(minutes=30), chunk_table="chunk_history",
                )
                await owner.execute(
                    "UPDATE document_version SET sync_quarter = '2027-Q1' WHERE version_id = $1", v_rev_pend
                )

                # 1C. A급 문서(소관 HR, 열람 FIN): 부서 관리자(HR) 거부 404 + acl_denied, ADMIN 승인 허용 + 엣지 0건
                await _insert_doc(
                    owner, "APR-GRA-001", "기밀 승인 문서", pack="ecommerce", dept="HR",
                    level="A", allowed=["FIN"], review_needed=True, review_reason="sensitive_dept",
                )
                v_gra = await _insert_ver(
                    owner, "APR-GRA-001", "v1.0", "pending_review",
                    head=_full_header(
                        "APR-GRA-001", title="기밀 승인 완료", pack="ecommerce", dept="HR",
                        allowed=["FIN"], level="A", review_reason="sensitive_dept", step_next=["APR-TGT-001"],
                    ),
                    body="# 기밀 본문\n이커머스정산키워드 기밀 내용\n",
                    start=today, created_at=now - timedelta(minutes=20), chunk_table="chunk_history",
                )

                # 1D. 대기 중 열람 값/소관 부서 변경 → SKIP:STATE_CHANGED, 청크 없음 → DATA:CHUNKS_MISSING, 깨진 머리말 → DATA:HEADER_INVALID
                await _insert_doc(
                    owner, "APR-SKIP-001", "대기 중 상태 변경", dept="FIN", level="C", allowed=["ALL_EMP"],
                    review_needed=True, review_reason="low_confidence",
                )
                v_skip = await _insert_ver(
                    owner, "APR-SKIP-001", "v1.0", "pending_review",
                    head=_full_header("APR-SKIP-001", title="대기 중 상태 변경"),
                    body="# 본문\n내용\n", start=today, chunk_table="chunk_history",
                )
                await _insert_doc(
                    owner, "APR-NOCHK-001", "청크 없음", dept="FIN", level="C", allowed=["ALL_EMP"],
                    review_needed=True, review_reason="low_confidence",
                )
                v_nochk = await _insert_ver(
                    owner, "APR-NOCHK-001", "v1.0", "pending_review",
                    head=_full_header("APR-NOCHK-001", title="청크 없음"),
                    body="# 본문\n청크 없음\n", start=today, chunk_table=None,
                )
                await _insert_doc(
                    owner, "APR-BADHD-001", "머리말 오류", dept="FIN", level="C", allowed=["ALL_EMP"],
                    review_needed=True, review_reason="low_confidence",
                )
                v_badhd = await _insert_ver(
                    owner, "APR-BADHD-001", "v1.0", "pending_review",
                    # 열람 값은 문서와 같게 둬 접수 범위 판정(409)을 지나 워커 머리말 검사까지 감
                    head="---\ndoc_id: APR-BADHD-001\ntitle: 깨진머리말\ndoc_type: invalid_type\n"
                         "allowed_depts: [ALL_EMP]\nsecurity_level: C\n---\n",
                    body="# 본문\n머리말 오류\n", start=today, chunk_table="chunk_history",
                )

                # 보관 저장소 없는 워커(archive_store=None)로 승인 전량 처리 검증
                worker = Worker(pipe_pool, None, CountingEmbedder(), tokenizer, archive_store=None)
                app = _make_app(app_pool)

                async with http(app) as client:
                    # 사유 치명 개인정보 → 400 VALIDATION_FAILED
                    r_pii = await client.post(
                        f"{DOCS}/APR-NEW-001/versions/{v_new}/approve",
                        json={"reason": "주민번호 900101-1234567"},
                        headers=_as("fin"),
                    )
                    assert r_pii.status_code == 400
                    assert r_pii.json()["error"]["issues"] == ["DATA:PII_IN_REASON:resident_registration_number"]

                    # 검수 대기 아닌 판 승인 → 409 REVIEW_VERSION_CHANGED
                    r_changed = await client.post(
                        f"{DOCS}/APR-REV-001/versions/{v_rev_cur}/approve", headers=_as("fin")
                    )
                    assert r_changed.status_code == 409
                    assert r_changed.json()["error"]["code"] == "REVIEW_VERSION_CHANGED"
                    assert r_changed.json()["error"]["detail"] == {"version_status": "active"}

                    # 감사 쓰기 실패(22차 1-1) 시 pipeline_job 도 함께 롤백
                    real_record = audit.record
                    monkeypatch.setattr(doc_admin.audit, "record", AsyncMock(side_effect=asyncpg.PostgresConnectionError("lost")))
                    try:
                        r_503 = await client.post(f"{DOCS}/APR-NEW-001/versions/{v_new}/approve", headers=_as("fin"))
                        assert r_503.status_code == 503
                        assert await owner.fetchval("SELECT count(*) FROM pipeline_job WHERE doc_id = 'APR-NEW-001'") == 0
                    finally:
                        monkeypatch.setattr(doc_admin.audit, "record", real_record)

                    # 1A: DEPT_MANAGER 승인 요청(연락처 가림 경고 포함) → 202
                    r_new = await client.post(
                        f"{DOCS}/APR-NEW-001/versions/{v_new}/approve",
                        json={"reason": "담당자 010-1234-5678 확인"},
                        headers=_as("fin"),
                    )
                    assert r_new.status_code == 202
                    _assert_private_no_store(r_new)
                    j_new = r_new.json()
                    assert j_new["warnings"] == ["WARN:PII_IN_REASON"]
                    assert j_new["status_url"] == f"{DOCS}/restore-jobs/{j_new['job_id']}"

                    # 6.3 대기 중(queued) · 처리 중(processing) 조회: 소관 부서 관리자 200, 타 부서 관리자 404, ADMIN 200
                    st_q = await client.get(j_new["status_url"], headers=_as("fin"))
                    assert st_q.status_code == 200
                    _assert_private_no_store(st_q)
                    st_q_body = st_q.json()
                    assert (st_q_body["doc_id"], st_q_body["kind"], st_q_body["state"], st_q_body["result_code"]) == (
                        "APR-NEW-001", "approve", "queued", None
                    )
                    assert st_q_body["target_version_id"] == str(v_new)
                    assert st_q_body["requested_at"] is not None and st_q_body["finished_at"] is None
                    assert (await client.get(j_new["status_url"], headers=_as("hr"))).status_code == 404
                    assert (await client.get(j_new["status_url"], headers=_as("admin"))).status_code == 200
                    await owner.execute("UPDATE pipeline_job SET job_status = 'processing' WHERE job_id = $1", uuid.UUID(j_new["job_id"]))
                    st_p = (await client.get(j_new["status_url"], headers=_as("fin"))).json()
                    assert (st_p["state"], st_p["kind"], st_p["finished_at"]) == ("processing", "approve", None)
                    await owner.execute("UPDATE pipeline_job SET job_status = 'pending' WHERE job_id = $1", uuid.UUID(j_new["job_id"]))

                    # 워커 실행 (archive_store=None) → done
                    await one(worker, pipe_pool)
                    st_done = await client.get(j_new["status_url"], headers=_as("fin"))
                    assert st_done.status_code == 200
                    st_done_body = st_done.json()
                    assert (st_done_body["state"], st_done_body["kind"], st_done_body["result_code"]) == ("done", "approve", None)
                    assert st_done_body["target_version_id"] == str(v_new)
                    assert st_done_body["requested_at"] is not None and st_done_body["finished_at"] is not None

                    # 새 문서 승인 결과 검증
                    doc_new = await owner.fetchrow("SELECT * FROM document WHERE doc_id = 'APR-NEW-001'")
                    assert (
                        doc_new["current_version_id"], doc_new["title"], doc_new["doc_type"], doc_new["source_tier"],
                        doc_new["knowledge_pack"], doc_new["classification_method"], doc_new["sync_quarter"],
                        doc_new["is_admin_review_needed"], doc_new["review_reason"],
                    ) == (v_new, "새 OJT 승인 문서", "ojt_guide", 2, "ecommerce", "auto_dict_rule", "2026-Q4", False, None)
                    ver_new = await owner.fetchrow("SELECT version_status, effective_to FROM document_version WHERE version_id = $1", v_new)
                    assert (ver_new["version_status"], ver_new["effective_to"]) == ("active", new_end)
                    assert await current_chunks(owner, v_new, "APR-NEW-001")
                    assert not await history_chunks(owner, v_new, "APR-NEW-001")
                    c_concepts = await owner.fetchval("SELECT concept_ids FROM chunk WHERE version_id = $1 LIMIT 1", v_new)
                    assert "CON-PR6-ECOM" in c_concepts and "CON-PR6-ITS" not in c_concepts
                    edges_new = await owner.fetch(
                        "SELECT relation_type, object_key FROM knowledge_assertion WHERE source_doc_id = 'APR-NEW-001' AND is_active"
                    )
                    assert {(r["relation_type"], r["object_key"]) for r in edges_new} == {
                        ("precedes", "APR-TGT-001"), ("requiresForm", "FORM-PR6-01")
                    }
                    rt_row = await owner.fetchrow("SELECT status, decided_by, decided_at FROM review_task WHERE task_id = $1", classify_task)
                    assert rt_row["status"] == "approved" and rt_row["decided_by"] == FIN and rt_row["decided_at"] is not None

                    # 1B: 개정 판 승인
                    r_rev = await client.post(f"{DOCS}/APR-REV-001/versions/{v_rev_pend}/approve", headers=_as("fin"))
                    assert r_rev.status_code == 202
                    await one(worker, pipe_pool)
                    assert (await client.get(r_rev.json()["status_url"], headers=_as("fin"))).json()["state"] == "done"
                    doc_rev = await owner.fetchrow("SELECT * FROM document WHERE doc_id = 'APR-REV-001'")
                    assert (
                        doc_rev["current_version_id"], doc_rev["title"], doc_rev["doc_type"], doc_rev["source_tier"],
                        doc_rev["knowledge_pack"], doc_rev["classification_method"], doc_rev["sync_quarter"],
                        doc_rev["is_abandoned"], doc_rev["abandoned_at"],
                        doc_rev["dept_owner"], doc_rev["security_level"], list(doc_rev["allowed_depts"]), doc_rev["is_discoverable"],
                        doc_rev["is_admin_review_needed"], doc_rev["review_reason"],
                    ) == (
                        v_rev_pend, "개정 제목", "standard_template", 2,
                        "ecommerce", "auto_dict_rule", "2027-Q1",
                        False, None,
                        "FIN", "B", ["FIN"], True,
                        True, "quarterly_overdue",
                    )
                    old_ver = await owner.fetchrow("SELECT version_status, effective_to FROM document_version WHERE version_id = $1", v_rev_cur)
                    new_ver = await owner.fetchrow("SELECT version_status, effective_to FROM document_version WHERE version_id = $1", v_rev_pend)
                    assert (old_ver["version_status"], old_ver["effective_to"]) == ("archived", rev_start - timedelta(days=1))
                    assert (new_ver["version_status"], new_ver["effective_to"]) == ("active", rev_end)
                    assert not await current_chunks(owner, v_rev_cur, "APR-REV-001")
                    assert await history_chunks(owner, v_rev_cur, "APR-REV-001")
                    assert await current_chunks(owner, v_rev_pend, "APR-REV-001")
                    assert not await history_chunks(owner, v_rev_pend, "APR-REV-001")
                    assert await owner.fetchval(
                        "SELECT is_active FROM knowledge_assertion WHERE source_doc_id = 'APR-REV-001' AND evidence_version_id = $1",
                        v_rev_cur,
                    ) is False
                    active_rev_edges = await owner.fetch(
                        "SELECT evidence_version_id, security_level, allowed_depts FROM knowledge_assertion"
                        " WHERE source_doc_id = 'APR-REV-001' AND is_active"
                    )
                    assert [(r["evidence_version_id"], r["security_level"], list(r["allowed_depts"])) for r in active_rev_edges] == [
                        (v_rev_pend, "B", ["FIN"])
                    ]

                    # 1C: A급 문서 승인(부서 관리자 거부 404 + acl_denied, ADMIN 소속 밖 승인 + 6.3 조회 + 엣지 0건 + concept_ids [])
                    r_gra_deny = await client.post(f"{DOCS}/APR-GRA-001/versions/{v_gra}/approve", headers=_as("hr"))
                    assert r_gra_deny.status_code == 404
                    await later.drain()
                    deny_row = await owner.fetchrow(
                        "SELECT detail_json::text AS d FROM auth_audit_log WHERE action = 'acl_denied'"
                        " AND detail_json->>'doc_id' = 'APR-GRA-001' ORDER BY created_at DESC LIMIT 1"
                    )
                    assert json.loads(deny_row["d"])["via"] == "review"
                    assert json.loads(deny_row["d"])["reason"] == "grade_a_denied"

                    assert (await client.post(f"{DOCS}/APR-GRA-001/versions/{v_gra}/approve", headers=_as("admin"))).status_code == 404
                    r_gra_ok = await client.post(f"{DOCS}/APR-GRA-001/versions/{v_gra}/approve", headers=_as("company_admin"))
                    assert r_gra_ok.status_code == 202
                    await one(worker, pipe_pool)
                    gra_st = (await client.get(r_gra_ok.json()["status_url"], headers=_as("admin"))).json()
                    assert (gra_st["state"], gra_st["kind"], gra_st["target_version_id"]) == ("done", "approve", str(v_gra))
                    assert await owner.fetchval("SELECT count(*) FROM knowledge_assertion WHERE source_doc_id = 'APR-GRA-001'") == 0
                    assert await owner.fetchval("SELECT concept_ids FROM chunk WHERE version_id = $1 LIMIT 1", v_gra) == []

                    # 1D-1: 대기 중인 승인 + 7.1 ACL 변경 → SKIP:STATE_CHANGED
                    r_skip = await client.post(f"{DOCS}/APR-SKIP-001/versions/{v_skip}/approve", headers=_as("fin"))
                    assert r_skip.status_code == 202
                    r_acl = await client.patch(f"{DOCS}/APR-SKIP-001/acl", json={"dept_owner": "HR"}, headers=_as("admin"))
                    assert r_acl.status_code == 200
                    await one(worker, pipe_pool)
                    skip_st = (await client.get(r_skip.json()["status_url"], headers=_as("admin"))).json()
                    assert (skip_st["state"], skip_st["result_code"], skip_st["kind"], skip_st["target_version_id"]) == (
                        "skipped", "SKIP:STATE_CHANGED", "approve", str(v_skip)
                    )
                    assert skip_st["requested_at"] is not None and skip_st["finished_at"] is not None
                    # 소관 부서가 HR 로 바뀌었으므로 옛 부서 관리자(fin)는 404, 새 부서 관리자(hr)는 200
                    assert (await client.get(r_skip.json()["status_url"], headers=_as("fin"))).status_code == 404
                    assert (await client.get(r_skip.json()["status_url"], headers=_as("hr"))).status_code == 200

                    # 1D-2: chunk_history 누락 검수 대기 판 → DATA:CHUNKS_MISSING (S3 폴백 금지)
                    r_nochk = await client.post(f"{DOCS}/APR-NOCHK-001/versions/{v_nochk}/approve", headers=_as("fin"))
                    assert r_nochk.status_code == 202
                    await one(worker, pipe_pool)
                    nochk_st = (await client.get(r_nochk.json()["status_url"], headers=_as("fin"))).json()
                    assert (nochk_st["state"], nochk_st["result_code"], nochk_st["kind"], nochk_st["target_version_id"]) == (
                        "failed", "DATA:CHUNKS_MISSING", "approve", str(v_nochk)
                    )

                    # 1D-3: 잘못된 머리말 검수 대기 판 → DATA:HEADER_INVALID
                    r_badhd = await client.post(f"{DOCS}/APR-BADHD-001/versions/{v_badhd}/approve", headers=_as("fin"))
                    assert r_badhd.status_code == 202
                    await one(worker, pipe_pool)
                    badhd_st = (await client.get(r_badhd.json()["status_url"], headers=_as("fin"))).json()
                    assert (badhd_st["state"], badhd_st["result_code"], badhd_st["kind"], badhd_st["target_version_id"]) == (
                        "failed", "DATA:HEADER_INVALID", "approve", str(v_badhd)
                    )

                    # 1E: 종료일이 지났으나 00:05 정리 전(active) 현행이 있는 문서의 검수 승인 → DB current_version_id 기준 정상 완료
                    await _insert_doc(
                        owner, "APR-EXP-001", "만료 직전 현행 문서", dept="FIN", level="C", allowed=["ALL_EMP"],
                        review_needed=True, review_reason="low_confidence",
                    )
                    v_exp_cur = await _insert_ver(
                        owner, "APR-EXP-001", "v1.0", "active",
                        head=_full_header("APR-EXP-001", title="만료 직전 현행 문서"),
                        body="# 만료된 active\n", start=date(2025, 1, 1), end=today - timedelta(days=1),
                        current=True, chunk_table="chunk",
                    )
                    v_exp_pend = await _insert_ver(
                        owner, "APR-EXP-001", "v1.1", "pending_review",
                        head=_full_header("APR-EXP-001", title="만료 후 개정 승인"),
                        body="# 새 개정\n", start=today, chunk_table="chunk_history",
                    )
                    r_exp = await client.post(f"{DOCS}/APR-EXP-001/versions/{v_exp_pend}/approve", headers=_as("fin"))
                    assert r_exp.status_code == 202
                    await one(worker, pipe_pool)
                    exp_st = (await client.get(r_exp.json()["status_url"], headers=_as("fin"))).json()
                    assert (exp_st["state"], exp_st["kind"]) == ("done", "approve")
                    assert await owner.fetchval("SELECT version_status FROM document_version WHERE version_id = $1", v_exp_cur) == "archived"
                    assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'APR-EXP-001'") == v_exp_pend

    asyncio.run(run())


# --- 2. 되돌리기 · 되살리기 · 동시 중복 202 · 급히 내리기 교차 · 버킷 없는 워커(극구판 OPS:ARCHIVE_UNCONFIGURED) ----


def test_rollback_reactivate_duplicate_202_unpublish_cross_and_bucketless_worker(tokenizer):
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            today = today_kst()
            now = datetime.now(KST)

            async with role_pool(db, "rag_app", max_size=4) as app_pool, role_pool(db, "rag_pipeline", max_size=2) as pipe_pool:
                # 2A. 되돌리기/되살리기 기본 문서(v1.0 archived in chunk_history, v1.1 active in chunk)
                await _insert_doc(owner, "RBL-DOC-001", "되돌리기 시험 문서", dept="FIN", level="C", allowed=["ALL_EMP"])
                v_rb_old = await _insert_ver(
                    owner, "RBL-DOC-001", "v1.0", "archived",
                    head=_full_header("RBL-DOC-001", title="되돌리기 시험 문서", method="manual_frontmatter"),
                    body="# v1.0 본문\n이전 기준\n",
                    start=date(2026, 1, 1), end=date(2026, 5, 31), created_at=now - timedelta(days=20), chunk_table="chunk_history",
                )
                v_rb_cur = await _insert_ver(
                    owner, "RBL-DOC-001", "v1.1", "active",
                    head=_full_header("RBL-DOC-001", title="되돌리기 시험 문서", method="manual_frontmatter"),
                    body="# v1.1 본문\n현재 기준\n",
                    start=date(2026, 6, 1), created_at=now - timedelta(days=10), current=True, chunk_table="chunk",
                )

                # 2B. 퇴사자 폐기 판(PII_PURGED) 및 이전 판 없음(NO_PREVIOUS)
                await _insert_doc(owner, "RBL-PUR-001", "퇴사자 폐기 문서", dept="FIN", level="C", allowed=["ALL_EMP"])
                v_pur_old = await _insert_ver(owner, "RBL-PUR-001", "v1.0", "archived", pii_purged=True, created_at=now - timedelta(days=30))
                v_pur_cur = await _insert_ver(owner, "RBL-PUR-001", "v1.1", "active", current=True, chunk_table="chunk")

                await _insert_doc(owner, "RBL-ONE-001", "단일 판 문서", dept="FIN", level="C", allowed=["ALL_EMP"])
                v_one_cur = await _insert_ver(owner, "RBL-ONE-001", "v1.0", "active", current=True, chunk_table="chunk")

                # 2C. A급 문서(소속 밖 ADMIN 404 + acl_denied)
                await _insert_doc(owner, "RBL-GRA-001", "A급 되돌리기", dept="HR", level="A", allowed=["HR"])
                v_gra_old = await _insert_ver(owner, "RBL-GRA-001", "v1.0", "archived", chunk_table="chunk_history")
                v_gra_cur = await _insert_ver(owner, "RBL-GRA-001", "v1.1", "active", current=True, chunk_table="chunk")

                # 2D. 급히 내리기 → 내리기 대조 전 즉시 되살리기 · 승인 교차 시험 문서
                await _insert_doc(owner, "CRS-DOC-001", "교차 시험 문서", dept="FIN", level="C", allowed=["ALL_EMP"],
                                  review_needed=True, review_reason="low_confidence")
                v_crs_cur = await _insert_ver(
                    owner, "CRS-DOC-001", "v1.0", "active",
                    head=_full_header("CRS-DOC-001", title="교차 시험 문서", method="manual_frontmatter"),
                    body="# 교차 v1.0\n", start=date(2026, 1, 1), current=True, chunk_table="chunk",
                )
                v_crs_pend = await _insert_ver(
                    owner, "CRS-DOC-001", "v1.1", "pending_review",
                    head=_full_header("CRS-DOC-001", title="교차 v1.1 승인", method="auto_dict_rule"),
                    body="# 교차 v1.1\n", start=today, chunk_table="chunk_history",
                )

                # 2E. 극구판(PG 청크 0, 보관 URI 고정) → 버킷 없는 워커에서 OPS:ARCHIVE_UNCONFIGURED
                await _insert_doc(owner, "OLD-ARC-001", "극구판 문서", dept="FIN", level="C", allowed=["ALL_EMP"])
                v_old_arc = await _insert_ver(
                    owner, "OLD-ARC-001", "v1.0", "archived",
                    head=_full_header("OLD-ARC-001", title="극구판 문서", method="manual_frontmatter"),
                    body="# 극구판\n", start=date(2020, 1, 1), end=date(2021, 1, 1), chunk_table=None,
                )
                await owner.execute(
                    "UPDATE document_version SET chunk_archive_uri = $2, chunk_archive_version_id = 'v1',"
                    " chunk_archive_sha256 = $3 WHERE version_id = $1",
                    v_old_arc, f"s3://archive-bucket/content/{v_old_arc}.json", "b" * 64,
                )

                # 6.3 에 ingest 작업 UUID 를 넘기면 404 여야 함
                ingest_jid = uuid.uuid4()
                await owner.execute(
                    "INSERT INTO pipeline_job (job_id, job_type, job_status, doc_lineage_key)"
                    " VALUES ($1, 'ingest', 'reserved', 'RBL-DOC-001')",
                    ingest_jid,
                )

                worker = Worker(pipe_pool, None, CountingEmbedder(), tokenizer, archive_store=None)
                app = _make_app(app_pool)

                async with http(app) as client:
                    # 6.3 ingest 작업 ID / 없는 ID → 404
                    assert (await client.get(f"{DOCS}/restore-jobs/{ingest_jid}", headers=_as("admin"))).status_code == 404
                    assert (await client.get(f"{DOCS}/restore-jobs/{uuid.uuid4()}", headers=_as("admin"))).status_code == 404

                    # 6.1 / 6.2 A급 소속 밖 ADMIN → 404 + acl_denied(via=rollback / reactivate)
                    r_ga_rb = await client.post(
                        f"{DOCS}/RBL-GRA-001/rollback", json={"current_version_id": str(v_gra_cur)}, headers=_as("admin")
                    )
                    assert r_ga_rb.status_code == 404
                    r_ga_re = await client.post(
                        f"{DOCS}/RBL-GRA-001/reactivate", json={"version_id": str(v_gra_old), "effective_to": None},
                        headers=_as("admin"),
                    )
                    assert r_ga_re.status_code == 404
                    await later.drain()
                    vias = {
                        json.loads(r["d"])["via"]
                        for r in await owner.fetch(
                            "SELECT detail_json::text AS d FROM auth_audit_log"
                            " WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'RBL-GRA-001'"
                        )
                    }
                    assert vias == {"rollback", "reactivate"}

                    # 6.1 409 오류들: CURRENT_CHANGED · NO_PREVIOUS · PII_PURGED
                    r_cc = await client.post(
                        f"{DOCS}/RBL-DOC-001/rollback", json={"current_version_id": str(v_rb_old)}, headers=_as("admin")
                    )
                    assert r_cc.status_code == 409 and r_cc.json()["error"]["detail"] == {"reason": "CURRENT_CHANGED"}
                    r_np = await client.post(
                        f"{DOCS}/RBL-ONE-001/rollback", json={"current_version_id": str(v_one_cur)}, headers=_as("admin")
                    )
                    assert r_np.status_code == 409 and r_np.json()["error"]["detail"] == {"reason": "NO_PREVIOUS"}
                    r_pp = await client.post(
                        f"{DOCS}/RBL-PUR-001/rollback", json={"current_version_id": str(v_pur_cur)}, headers=_as("admin")
                    )
                    assert r_pp.status_code == 409 and r_pp.json()["error"]["detail"] == {"reason": "PII_PURGED"}
                    # 급히 내린 뒤 퇴사자 폐기 판 되살리기 → 409 PII_PURGED
                    assert (await client.post(f"{DOCS}/RBL-PUR-001/unpublish", json={"reason": "시험 중단"}, headers=_as("admin"))).status_code == 200
                    r_re_pp = await client.post(
                        f"{DOCS}/RBL-PUR-001/reactivate", json={"version_id": str(v_pur_old), "effective_to": None},
                        headers=_as("admin"),
                    )
                    assert r_re_pp.status_code == 409 and r_re_pp.json()["error"]["detail"] == {"reason": "PII_PURGED"}

                    # 6.2 422 · 409 오류들: 과거 종료일 · HAS_ACTIVE · NOT_ARCHIVED · PII_PURGED
                    r_past = await client.post(
                        f"{DOCS}/RBL-DOC-001/reactivate",
                        json={"version_id": str(v_rb_old), "effective_to": (today - timedelta(days=1)).isoformat()},
                        headers=_as("admin"),
                    )
                    assert r_past.status_code == 422 and r_past.json()["error"]["field"] == "effective_to"
                    r_ha = await client.post(
                        f"{DOCS}/RBL-DOC-001/reactivate",
                        json={"version_id": str(v_rb_old), "effective_to": None},
                        headers=_as("admin"),
                    )
                    assert r_ha.status_code == 409 and r_ha.json()["error"]["detail"] == {"reason": "HAS_ACTIVE"}

                    # 동시 중복 202 (되돌리기): 두 요청 모두 같은 job_id, 작업 1건 · 감사 1건
                    rb1, rb2 = await asyncio.gather(
                        client.post(f"{DOCS}/RBL-DOC-001/rollback", json={"current_version_id": str(v_rb_cur)}, headers=_as("admin")),
                        client.post(f"{DOCS}/RBL-DOC-001/rollback", json={"current_version_id": str(v_rb_cur)}, headers=_as("admin")),
                    )
                    assert rb1.status_code == 202 and rb2.status_code == 202
                    assert rb1.json()["job_id"] == rb2.json()["job_id"]
                    assert await owner.fetchval("SELECT count(*) FROM pipeline_job WHERE doc_id = 'RBL-DOC-001' AND job_type = 'restore'") == 1
                    assert await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'doc_rollback' AND detail_json->>'doc_id' = 'RBL-DOC-001'"
                    ) == 1

                    # 버킷 없는 워커로 보존 범위 내 rollback → done
                    await one(worker, pipe_pool)
                    rb_st = (await client.get(rb1.json()["status_url"], headers=_as("admin"))).json()
                    assert (rb_st["state"], rb_st["kind"], rb_st["target_version_id"]) == ("done", "rollback", str(v_rb_old))
                    assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'RBL-DOC-001'") == v_rb_old
                    assert await current_chunks(owner, v_rb_old, "RBL-DOC-001")
                    assert await history_chunks(owner, v_rb_cur, "RBL-DOC-001")

                    # 교차 ①: 급히 내리기(5.1) 직후(내리기 대조 전, 청크가 아직 chunk 에 있음) 되살리기(6.2) 동시 중복 202 → done
                    r_unp = await client.post(
                        f"{DOCS}/CRS-DOC-001/unpublish", json={"reason": "긴급 중단"}, headers=_as("fin")
                    )
                    assert r_unp.status_code == 200
                    assert await current_chunks(owner, v_crs_cur, "CRS-DOC-001")  # 내리기 대조 전이라 chunk 에 잔존
                    # pending_review 판을 되살리려 하면 409 NOT_ARCHIVED
                    r_na = await client.post(
                        f"{DOCS}/CRS-DOC-001/reactivate", json={"version_id": str(v_crs_pend), "effective_to": None},
                        headers=_as("admin"),
                    )
                    assert r_na.status_code == 409 and r_na.json()["error"]["detail"] == {"reason": "NOT_ARCHIVED"}

                    re_end = today + timedelta(days=45)
                    re1, re2 = await asyncio.gather(
                        client.post(f"{DOCS}/CRS-DOC-001/reactivate",
                                    json={"version_id": str(v_crs_cur), "effective_to": re_end.isoformat()}, headers=_as("admin")),
                        client.post(f"{DOCS}/CRS-DOC-001/reactivate",
                                    json={"version_id": str(v_crs_cur), "effective_to": re_end.isoformat()}, headers=_as("admin")),
                    )
                    assert re1.status_code == 202 and re2.status_code == 202
                    assert re1.json()["job_id"] == re2.json()["job_id"]
                    assert await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'doc_reactivate' AND detail_json->>'doc_id' = 'CRS-DOC-001'"
                    ) == 1
                    await one(worker, pipe_pool)
                    re_st = (await client.get(re1.json()["status_url"], headers=_as("admin"))).json()
                    assert (re_st["state"], re_st["kind"], re_st["target_version_id"]) == ("done", "reactivate", str(v_crs_cur))
                    # 직후 내리기 대조가 돌아도 되살린 현행 청크는 chunk 에 그대로 유지
                    await reconcile_noncurrent_chunks(pipe_pool)
                    assert await current_chunks(owner, v_crs_cur, "CRS-DOC-001")
                    assert await owner.fetchval("SELECT effective_to FROM document_version WHERE version_id = $1", v_crs_cur) == re_end

                    # 교차 ②: 다시 급히 내리기 직후(내리기 대조 전) 검수 대기 판(v1.1) 승인 동시 중복 202 → done + 내리기 대조가 v1.0 정리
                    assert (await client.post(
                        f"{DOCS}/CRS-DOC-001/unpublish", json={"reason": "승인 전 중단"}, headers=_as("fin")
                    )).status_code == 200
                    ap1, ap2 = await asyncio.gather(
                        client.post(f"{DOCS}/CRS-DOC-001/versions/{v_crs_pend}/approve", headers=_as("fin")),
                        client.post(f"{DOCS}/CRS-DOC-001/versions/{v_crs_pend}/approve", headers=_as("fin")),
                    )
                    assert ap1.status_code == 202 and ap2.status_code == 202
                    assert ap1.json()["job_id"] == ap2.json()["job_id"]
                    assert await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'doc_approve' AND detail_json->>'doc_id' = 'CRS-DOC-001'"
                    ) == 1
                    await one(worker, pipe_pool)
                    assert (await client.get(ap1.json()["status_url"], headers=_as("fin"))).json()["state"] == "done"
                    assert await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = 'CRS-DOC-001'") == v_crs_pend
                    assert await current_chunks(owner, v_crs_pend, "CRS-DOC-001")
                    # 내리기 대조 실행 후 v1.0 청크는 chunk_history 로 이동하고 새 현행 v1.1 만 chunk 에 남음
                    await reconcile_noncurrent_chunks(pipe_pool)
                    assert not await current_chunks(owner, v_crs_cur, "CRS-DOC-001")
                    assert await history_chunks(owner, v_crs_cur, "CRS-DOC-001")
                    assert await current_chunks(owner, v_crs_pend, "CRS-DOC-001")

                    # 극구판 복원 + 버킷 없는 워커 → OPS:ARCHIVE_UNCONFIGURED
                    r_old = await client.post(
                        f"{DOCS}/OLD-ARC-001/reactivate",
                        json={"version_id": str(v_old_arc), "effective_to": None},
                        headers=_as("admin"),
                    )
                    assert r_old.status_code == 202
                    await one(worker, pipe_pool)
                    old_st = (await client.get(r_old.json()["status_url"], headers=_as("admin"))).json()
                    assert (old_st["state"], old_st["result_code"], old_st["kind"], old_st["target_version_id"]) == (
                        "failed", "OPS:ARCHIVE_UNCONFIGURED", "reactivate", str(v_old_arc)
                    )
                    assert old_st["requested_at"] is not None and old_st["finished_at"] is not None

    asyncio.run(run())


# --- 3. RustFS 실제 보관 버킷 + 6.1 되돌리기 + 6.3 결과 끝까지 ------------------------------------------------


def test_rustfs_purged_old_version_rollback_via_api_and_restore_job_status(tokenizer):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pipe_pool, \
                   role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_batch") as batch_pool:
            owner = db.owner
            await apply_increment(owner, "20261208_02_document_archive_pin")
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            task, rows, originals = await archived_fixture(owner, pipe_pool, s3, raw, bucket, tokenizer)
            low, mid = rows["v1.0"]["version_id"], rows["v1.1"]["version_id"]
            assert await batch_pool.fetchval(PURGE, DOC) == len(originals[low])
            assert not await history_chunks(owner, low, DOC)
            await shift_to_middle(owner, rows)

            app = _make_app(app_pool)
            async with http(app) as client:
                r = await client.post(
                    f"{DOCS}/{DOC}/rollback",
                    json={"current_version_id": str(mid), "reason": "구버전 복구"},
                    headers=_as("company_admin"),
                )
                assert r.status_code == 202
                _assert_private_no_store(r)
                st_q = (await client.get(r.json()["status_url"], headers=_as("admin"))).json()
                assert (st_q["state"], st_q["kind"], st_q["target_version_id"]) == ("queued", "rollback", str(low))

                await one(task, pipe_pool)

                st_done = (await client.get(r.json()["status_url"], headers=_as("admin"))).json()
                assert (st_done["state"], st_done["result_code"], st_done["kind"], st_done["target_version_id"]) == (
                    "done", None, "rollback", str(low)
                )
                assert st_done["requested_at"] is not None and st_done["finished_at"] is not None
                assert await current_chunks(owner, low, DOC) == originals[low]
                assert await history_chunks(owner, mid, DOC) == originals[mid]

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_abandoned_document_pending_reupload_clears_abandoned_and_returns_to_draft_on_reject(tokenizer):
    """문서 관리 §4.3 회귀: 버림 문서에 검수 대기 새 판 재업로드 시 is_abandoned 해제 및 재반려 시 view=draft 복귀."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pipe_pool, role_pool(db, "rag_app") as app_pool:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            today = today_kst()
            now = datetime.now(KST)
            doc_id = "ABN-PEND-001"
            await _insert_doc(
                owner, doc_id, "버려진 초안 문서", dept="FIN", level="C", allowed=["ALL_EMP"],
                abandoned=True,
            )
            await owner.execute("UPDATE document SET classification_method = 'auto_dict_rule' WHERE doc_id = $1", doc_id)
            await _insert_ver(
                owner, doc_id, "v1.0", "rejected",
                head=_full_header(doc_id, title="버려진 초안 문서", start=today.isoformat()),
                body="# 버려진 초안 문서\n초기 반려 본문입니다.\n",
                start=today, created_at=now - timedelta(days=2),
            )

            store = MemoryOriginalStore()

            async def classify(job, source):
                assert job.lineage == doc_id and not source.has_header
                return {
                    "doc_id": doc_id,
                    "title": "다시 올린 검수 대기 문서",
                    "doc_type": "official_policy",
                    "knowledge_pack": "it_service",
                    "source_tier": 1,
                    "dept_owner": "FIN",
                    "allowed_depts": ["ALL_EMP"],
                    "security_level": "C",
                    "review_reason": "low_confidence",
                    "confidence_score": 0.45,
                    "effective_from": today.isoformat(),
                }

            worker = Worker(pipe_pool, store, CountingEmbedder(), tokenizer, hooks={"classify": classify})
            app = _make_app(app_pool)
            async with http(app) as client:
                before = (await client.get(f"{DOCS}/{doc_id}", headers=_as("fin"))).json()
                assert before["state"] == "abandoned" and before["abandoned_at"] is not None

                data = "## 제1조\n버린 문서에 다시 올린 검수 대기 본문입니다.\n".encode()
                job = Job(
                    str(uuid.uuid4()), str(FIN), doc_id, f"s3://raw/{doc_id}.md", None,
                    hashlib.sha256(data).hexdigest(), str(uuid.uuid4()), trace_id="adm-abn",
                )
                intake = PgIntake(pipe_pool)
                async with intake.upload_session(job.job_id) as session:
                    await session.reserve(
                        job.job_id, doc_id, uploader=str(FIN), new_doc=False, trace_id="adm-abn",
                        reservation=Reservation(job.intake_id, "official_policy", job.warnings),
                    )
                    await session.prepare_put(job.job_id, job.sha256, len(data))
                    ref = store.put(doc_id, data, intake_id=job.intake_id, uploaded_by=str(FIN))
                    job.object_uri, job.object_version = ref.uri, ref.version_id
                    await session.record_intake(job, source_type="official_policy", detail={"intake_id": job.intake_id}, ip=None)

                await one(worker, pipe_pool)
                job_res = await owner.fetchrow("SELECT outcome, result_code FROM pipeline_job_result WHERE job_id = $1", uuid.UUID(job.job_id))
                assert (job_res["outcome"], job_res["result_code"]) == ("done", None)

                doc_row = await owner.fetchrow("SELECT is_abandoned, abandoned_at FROM document WHERE doc_id = $1", doc_id)
                assert (doc_row["is_abandoned"], doc_row["abandoned_at"]) == (False, None)

                after_upload = await client.get(f"{DOCS}/{doc_id}", headers=_as("fin"))
                assert after_upload.status_code == 200
                body_up = after_upload.json()
                assert body_up["state"] == "review_new" and body_up["abandoned_at"] is None
                assert body_up["pending"] is not None
                v_pend = body_up["pending"]["version_id"]

                r_rej = await client.post(
                    f"{DOCS}/{doc_id}/versions/{v_pend}/reject",
                    json={"reason": "내용 보완 후 재업로드 필요"},
                    headers=_as("fin"),
                )
                assert r_rej.status_code == 200, r_rej.text
                body_rej = r_rej.json()
                assert body_rej["state"] == "draft" and body_rej["abandoned_at"] is None

                r_draft = await client.get(DOCS, params={"view": "draft"}, headers=_as("fin"))
                assert r_draft.status_code == 200
                assert doc_id in [item["doc_id"] for item in r_draft.json()["documents"]]

    asyncio.run(run())


# --- 5. 승인 검수 권한(대기 판 머리말) · 복원 요청은 같은 내용만 같은 202, 다르면 409(인프라 리뷰 반영) ----------


def test_approve_review_access_and_restore_request_equality_as_real_rag_app():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _apply_pr6_increments(owner)
            await _seed_users(owner)
            today = today_kst()

            async def count(sql, *args):
                return await owner.fetchval(sql, *args)

            def jobs(did):
                return count("SELECT count(*) FROM pipeline_job WHERE doc_id = $1 AND job_type = 'restore'", did)

            def audits(action, did):
                return count("SELECT count(*) FROM auth_audit_log WHERE action = $1 AND detail_json->>'doc_id' = $2", action, did)

            async with role_pool(db, "rag_app") as app_pool:
                # 1. 승인 대상: 일반 문서 + HR A급 대기 판 / 자기 부서 A급 문서 + HR A급 대기 판 / 머리말 없는 대기 판
                pend = {}
                for did, lvl, alw, head in (
                    ("APV-GEN-001", "C", ["ALL_EMP"], _full_header("APV-GEN-001", title="대기 판 A급", allowed=["HR"], level="A")),
                    ("APV-OWNA-001", "A", ["FIN"], _full_header("APV-OWNA-001", title="대기 판 A급", allowed=["HR"], level="A")),
                    ("APV-UNR-001", "C", ["ALL_EMP"], ""),
                ):
                    await _insert_doc(owner, did, "검수 권한 승인", dept="FIN", level=lvl, allowed=alw,
                                      review_needed=True, review_reason="low_confidence")
                    pend[did] = await _insert_ver(owner, did, "v1.0", "pending_review", head=head)

                # 2 · 3 · 4 · 6: 활성 판 없이 보관 판만 있는 문서(되살리기 대상)
                arch = {}
                for did in ("REA-SAME-001", "REA-KIND-001", "REA-NOAU-001"):
                    await _insert_doc(owner, did, "되살리기 동등 비교", dept="FIN", level="C", allowed=["ALL_EMP"])
                    arch[did] = await _insert_ver(owner, did, "v1.0", "archived",
                                                  head=_full_header(did, title="보관 판"), end=today - timedelta(days=1))
                # 4. 같은 대상 판에 종류만 다른(rollback) 합성 작업 + 요청 감사 / 6. 요청 감사 없는 합성 작업
                synth = {did: uuid.uuid4() for did in ("REA-KIND-001", "REA-NOAU-001")}
                for did, job in synth.items():
                    await owner.execute(
                        "INSERT INTO pipeline_job (job_id, job_type, job_status, doc_lineage_key, doc_id, target_version_id)"
                        " VALUES ($1, 'restore', 'pending', $2, $2, $3)",
                        job, did, arch[did],
                    )
                await owner.execute(
                    "INSERT INTO auth_audit_log (action, actor_user_id, detail_json) VALUES ('doc_rollback', $1, $2::jsonb)",
                    FIN,
                    json.dumps({"doc_id": "REA-KIND-001", "version_id": str(arch["REA-KIND-001"]),
                                "job_id": str(synth["REA-KIND-001"]), "after": None,
                                "before": {"current_version_id": None, "current_effective_to": None, "security_level": "C",
                                           "allowed_depts": ["ALL_EMP"], "is_discoverable": False, "dept_owner": "FIN"}}),
                )

                def approve(did, actor):
                    return client.post(f"{DOCS}/{did}/versions/{pend[did]}/approve", headers=_as(actor))

                def reactivate(did, end):
                    return client.post(f"{DOCS}/{did}/reactivate", headers=_as("admin"),
                                       json={"version_id": str(arch[did]), "effective_to": end and end.isoformat()})

                def in_progress(res, job_id):
                    return res.status_code == 409 and res.json()["error"]["detail"] == {
                        "reason": "RESTORE_IN_PROGRESS", "job_id": str(job_id)}

                app = _make_app(app_pool)
                async with http(app) as client:
                    # 1. 부서 관리자 승인 404: 작업 0건 · doc_approve 0건 · acl_denied 이유
                    for did, reason in (("APV-GEN-001", "grade_a_denied"), ("APV-OWNA-001", "grade_a_denied"),
                                        ("APV-UNR-001", "header_unreadable")):
                        assert (await approve(did, "fin")).status_code == 404, did
                        assert (await jobs(did), await audits("doc_approve", did)) == (0, 0), did
                        await later.drain()
                        assert await count(
                            "SELECT detail_json->>'reason' FROM auth_audit_log"
                            " WHERE action = 'acl_denied' AND detail_json->>'doc_id' = $1", did) == reason, did

                    # 5. ADMIN(review_a 없음)은 404, COMPANY_ADMIN 도 문서(C 전 직원)가 대기 판(A HR)보다 넓으면 409 APPROVAL_ACL_CONFLICT
                    assert (await approve("APV-GEN-001", "admin")).status_code == 404
                    wide = await approve("APV-GEN-001", "company_admin")
                    assert (wide.status_code, wide.json()["error"]["detail"]) == (409, {"reason": "APPROVAL_ACL_CONFLICT"})
                    assert (await jobs("APV-GEN-001"), await audits("doc_approve", "APV-GEN-001")) == (0, 0)
                    r_fit = await client.patch(f"{DOCS}/APV-GEN-001/acl", headers=_as("company_admin"),
                                               json={"security_level": "A", "allowed_depts": ["HR"]})
                    assert r_fit.status_code == 200
                    ap1 = await approve("APV-GEN-001", "company_admin")
                    assert ap1.status_code == 202
                    r_acl = await client.patch(f"{DOCS}/APV-GEN-001/acl", headers=_as("company_admin"), json={"dept_owner": "HR"})
                    assert r_acl.status_code == 200
                    assert in_progress(await approve("APV-GEN-001", "company_admin"), ap1.json()["job_id"])
                    assert (await jobs("APV-GEN-001"), await audits("doc_approve", "APV-GEN-001")) == (1, 1)

                    # 2. 같은 되살리기 두 번 → 같은 job_id, 작업 · 감사 1건씩
                    end = today + timedelta(days=30)
                    re1, re2 = await reactivate("REA-SAME-001", end), await reactivate("REA-SAME-001", end)
                    assert re1.status_code == 202 and re2.status_code == 202
                    assert re1.json()["job_id"] == re2.json()["job_id"]
                    # 3. 종료일만 다른 되살리기 → 409(detail.job_id = 첫 작업), 작업 · 감사 그대로 1건씩
                    assert in_progress(await reactivate("REA-SAME-001", end + timedelta(days=1)), re1.json()["job_id"])
                    assert in_progress(await reactivate("REA-SAME-001", None), re1.json()["job_id"])
                    assert (await jobs("REA-SAME-001"), await audits("doc_reactivate", "REA-SAME-001")) == (1, 1)

                    # 4. 종류만 다른 작업(rollback)이 걸려 있으면 409
                    assert in_progress(await reactivate("REA-KIND-001", None), synth["REA-KIND-001"])
                    # 6. 요청 감사가 없는 작업이면 같은 요청이라고 단정하지 않고 409
                    assert in_progress(await reactivate("REA-NOAU-001", None), synth["REA-NOAU-001"])
                    #    결과 조회: 종류는 null, 진행 중이라 요청 시각은 작업을 넣은 시각
                    noau = await client.get(f"{DOCS}/restore-jobs/{synth['REA-NOAU-001']}", headers=_as("admin"))
                    assert noau.status_code == 200
                    noau_body = noau.json()
                    assert (noau_body["kind"], noau_body["state"]) == (None, "queued")
                    assert noau_body["requested_at"] is not None
                    for did in synth:
                        assert (await jobs(did), await audits("doc_reactivate", did)) == (1, 0), did

    asyncio.run(run())
