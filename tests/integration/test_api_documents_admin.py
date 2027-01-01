"""문서 관리 API PR 5(12개 경로) 실제 `rag_app` 계정 통합 시험(계획 §5 PR 5)."""
import asyncio
import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import asyncpg
import pytest
from fastapi import Request
from fakes import settings_snapshot
from integration_accounts import ISOLATED_LOGIN
from integration_common import apply_increment, fake_vec
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool

from readers import default_reader
from rag_api.audit import later
from rag_api import main as api_main
from rag_api.documents import admin as doc_admin
from rag_api.knowledge_engine.acl import access_filter
from rag_api.knowledge_engine.pg_backend import PgKeywordIndex
from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_pipeline.chunk_history import reconcile_noncurrent_chunks
from rag_shared import audit
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.current_version import KST, today_kst
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings import parse_setting
from rag_shared.review_tasks import DocTask, open_task, refresh_flags
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import header_or_empty

ADMIN_UID = uuid.UUID(int=2099)
EMP_UID = uuid.UUID(int=2098)
DOCS = "/admin/v1/documents"


def _ctx(uid, role, dept, *, extra=(), status="ACTIVE"):
    return AuthContext(
        principal_type="user",
        user_id=uid,
        status=status,
        role=role,
        dept_code=dept,
        extra_depts=tuple(extra),
        active_pack="it_service",
        snapshot_at=datetime.now(UTC),
    )


def _header(doc_id, *, dept="FIN", allowed=("ALL_EMP",), level="C", start="2026-01-01",
            chapter="ch02", review_reason=None, doc_type=None):
    lines = [
        "---",
        f"doc_id: {doc_id}",
        f"dept_owner: {dept}",
        f"allowed_depts: [{', '.join(allowed)}]",
        f"security_level: {level}",
        f"effective_from: {start}",
        f"chapter_id: {chapter}",
    ]
    if doc_type is not None:
        lines.append(f"doc_type: {doc_type}")
    if review_reason is not None:
        lines.append(f"review_reason: {review_reason}")
    lines.append("---")
    return "\n".join(lines) + "\n"


async def _seed_users(owner):
    await owner.execute(
        "INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, role, status, approved_at)"
        " VALUES ($1, $2, '김전사', 'COMMON', 'COMMON', 'admin', 'active', NOW())"
        " ON CONFLICT (user_id) DO NOTHING",
        ADMIN_UID,
        ISOLATED_LOGIN["doc_admin"],
    )
    await owner.execute("UPDATE user_account SET name = '박재무' WHERE user_id = $1", FIN)
    await owner.execute("UPDATE user_account SET name = '이인사' WHERE user_id = $1", HR)
    ontology._current = None
    await ontology.reload_if_changed(owner)


async def _insert_doc(owner, doc_id, title, *, doc_type="official_policy", pack="it_service",
                      dept="FIN", level="C", allowed=("ALL_EMP",), discoverable=False,
                      review_needed=False, review_reason=None, last_verified_at=None, abandoned=False):
    await owner.execute(
        "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner,"
        " security_level, allowed_depts, is_discoverable, is_admin_review_needed, review_reason,"
        " last_verified_at, is_abandoned, abandoned_at)"
        " VALUES ($1, $2, $3, 1, $4, $5, $6, $7, $8, $9, $10, $11, $12, CASE WHEN $12 THEN NOW() ELSE NULL END)",
        doc_id, title, doc_type, pack, dept, level, list(allowed), discoverable,
        review_needed, review_reason, last_verified_at, abandoned,
    )


async def mark_uploaded(conn, version_id):
    """이 판을 회사가 올린 판으로: 접수를 만들어 이음."""
    await conn.execute("WITH i AS (INSERT INTO document_intake (doc_lineage_key, source_type, object_uri, file_hash)"
                       " VALUES ($1::text, 'official_policy', 's3://raw/' || $1, 'a') RETURNING intake_id)"
                       " UPDATE document_version SET source_intake_id = i.intake_id FROM i WHERE version_id = $1::uuid", str(version_id))


async def _insert_ver(owner, doc_id, tag, status, *, body="# 본문\n내용입니다.\n", head="",
                      start=date(2026, 1, 1), end=None, created_at=None, current=False,
                      pii_purged=False, chunk_table=None, content_hash=None, uploaded=False):
    vid = uuid.uuid4()
    h = content_hash or ("a" * 64)
    await owner.execute(
        "INSERT INTO document_version (version_id, doc_id, doc_version, raw_markdown, content_hash,"
        " version_status, effective_from, effective_to, created_at, pii_purged_at)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, COALESCE($9, NOW()), CASE WHEN $10 THEN NOW() ELSE NULL END)",
        vid, doc_id, tag, head + body, h, status, start, end, created_at, pii_purged,
    )
    if uploaded:  # 회사가 올린 판에는 접수가 있음(팩으로 들어온 판에는 없음)
        await mark_uploaded(owner, vid)
    if status == "pending_review":  # 워커가 검수로 넘길 때처럼 할 일을 함께 엶
        dept = await owner.fetchval("SELECT dept_owner FROM document WHERE doc_id = $1", doc_id)
        await open_task(owner, DocTask("doc_classify", doc_id, vid), dept, header_or_empty(head).get("review_reason"))
    if current:
        await owner.execute("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", doc_id, vid)
    if chunk_table in ("chunk", "chunk_history"):
        cid = f"{doc_id}::{tag}::c001"
        content = body.strip() or "내용"
        await owner.execute(
            f"INSERT INTO {chunk_table} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
            " VALUES ($1, $2, $3, 1, '제1조', $4, to_tsvector('simple', $5), $6::halfvec)",
            cid, doc_id, vid, content, tsv_source(doc_id, "제1조", content), str(fake_vec(content)),
        )
    return vid


def _make_app(pool, cfg=None):
    app = api_main.create_app()
    app.state.pool = pool
    app.state.cfg = cfg or Config(database_url="postgresql://unused")
    app.state.active_pack = "it_service"

    contexts = {
        "company_admin": _ctx(ADMIN_UID, "COMPANY_ADMIN", "COMMON"),
        "admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"),
        "admin_hr": _ctx(ADMIN_UID, "ADMIN", "HR"),
        "fin": _ctx(FIN, "DEPT_MANAGER", "FIN"),
        "hr": _ctx(HR, "DEPT_MANAGER", "HR"),
        "hr_extra_fin": _ctx(HR, "DEPT_MANAGER", "HR", extra=("FIN",)),
        "emp": _ctx(EMP_UID, "EMPLOYEE", "FIN"),
        "newhire": _ctx(EMP_UID, "NEW_HIRE", "HR"),
    }

    async def auth(request: Request):
        return contexts[request.headers.get("x-actor", "admin")]

    app.dependency_overrides[get_auth_context] = auth
    return app


def _as(actor: str) -> dict[str, str]:
    return {"X-Actor": actor}


def _assert_private_no_store(res):
    assert res.headers.get("cache-control") == "private, no-store", res.headers


def test_list_and_detail_use_the_saved_review_cycle():
    """요청에 고정한 스냅샷의 주기로 기한 · 배지 · 종료 예정이 정해짐(기본값이 아니라)."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            await _seed_users(db.owner)
            today = today_kst()
            await _insert_doc(db.owner, "CYC-001", "주기 시험")
            await _insert_ver(db.owner, "CYC-001", "v1.0", "active", head=_header("CYC-001"), current=True, end=today + timedelta(days=60),
                              created_at=datetime.now(KST) - timedelta(days=62), uploaded=True)
            app = _make_app(pool)
            async with http(app) as client:
                async def seen(view):
                    listed = (await client.get(DOCS, params={"view": view}, headers=_as("fin"))).json()["documents"]
                    return "CYC-001" in [d["doc_id"] for d in listed]
                assert not await seen("unverified") and not await seen("expiring")
                app.state.settings_snapshot = settings_snapshot(departments={}, document_review_cycle=parse_setting(
                    "document_review_cycle", {"default_months": 2, "rules": [], "expiry_notice_days": 60}))
                assert await seen("unverified") and await seen("expiring")
                detail = (await client.get(f"{DOCS}/CYC-001", headers=_as("fin"))).json()
                assert detail["flags"] == {"expiring": True, "unverified": True} and detail["verify_due_on"] < today.isoformat()
    asyncio.run(run())


def test_diff_reads_the_current_body_even_when_its_header_date_is_broken():
    """현행 판의 본문은 머리말을 해석하지 않고 뗌. 대기 판의 머리말은 열람을 판정하므로 못 읽으면 지금처럼 열리지 않음."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            await _seed_users(db.owner)
            broken = _header("BRK-001").replace("2026-01-01", "2026-13-45")
            await _insert_doc(db.owner, "BRK-001", "깨진 머리말")
            await _insert_ver(db.owner, "BRK-001", "v1.0", "active", head=broken, body="# 본문\n옛 문장\n", current=True)
            good = await _insert_ver(db.owner, "BRK-001", "v1.1", "pending_review", head=_header("BRK-001", review_reason="low_confidence"),
                                     body="# 본문\n새 문장\n")
            async with http(_make_app(pool)) as client:
                diff = await client.get(f"{DOCS}/BRK-001/versions/{good}/diff", headers=_as("admin"))
                assert diff.status_code == 200 and "옛 문장" in diff.text and "2026-13-45" not in diff.text
                await db.owner.execute("UPDATE document_version SET raw_markdown = $2 WHERE version_id = $1", good, broken + "# 본문\n비밀 문장\n")
                with pytest.raises(ValueError):  # 서버에서는 500
                    await client.get(f"{DOCS}/BRK-001/versions/{good}/diff", headers=_as("admin"))
    asyncio.run(run())


# --- 1. 조회 3개 (3.1 목록 · 3.2 상세 · 3.3 변경점) + 실제 rag_app 권한 + 22차 3-1 + A급 ---------------------


def test_read_routes_scope_rejections_and_grade_a_as_real_rag_app():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            assert await apply_increment(owner, "20261209_01_review_task_update_grant") is True
            assert await apply_increment(owner, "20261209_01_review_task_update_grant") is False
            await _seed_users(owner)
            today = today_kst()
            now = datetime.now(KST)

            async with role_pool(db, "rag_app") as app_pool:
                assert await app_pool.fetchval("SELECT session_user") == "rag_app"
                # review_task 허용 열 외 UPDATE 는 42501 거부
                with pytest.raises(asyncpg.InsufficientPrivilegeError) as exc:
                    await app_pool.execute("UPDATE review_task SET reason = 'blocked'")
                assert exc.value.sqlstate == "42501"

                # 다중 팩 문서(base · it_service · ecommerce · benchmark) + 다양한 상태
                await _insert_doc(owner, "ADM-REV-001", "100%_특수\\검수문서", pack="ecommerce", dept="FIN",
                                  level="C", allowed=["ALL_EMP"], review_needed=True, review_reason="low_confidence")
                v_rev_cur = await _insert_ver(
                    owner, "ADM-REV-001", "v1.1", "active",
                    head=_header("ADM-REV-001", dept="FIN"), body="# 규정\n기존 30일 이내입니다.\n",
                    created_at=now - timedelta(days=20), current=True, chunk_table="chunk",
                )
                v_rev_old = await _insert_ver(
                    owner, "ADM-REV-001", "v1.0", "archived",
                    head=_header("ADM-REV-001", dept="FIN"), body="# 구본\n",
                    end=today - timedelta(days=5), created_at=now - timedelta(days=40), pii_purged=True,
                )
                v_rev_sup = await _insert_ver(
                    owner, "ADM-REV-001", "v1.2", "rejected",
                    head=_header("ADM-REV-001", dept="FIN"), body="# 덮어쓴 반려판\n",
                    created_at=now - timedelta(days=10),
                )
                v_rev_pend = await _insert_ver(
                    owner, "ADM-REV-001", "v1.10", "pending_review",
                    head=_header("ADM-REV-001", dept="FIN", review_reason="low_confidence", start="2027-01-01"),
                    body="# 규정\n개정 20일 이내입니다.\n",
                    start=date(2027, 1, 1), created_at=now - timedelta(hours=3), chunk_table="chunk_history",
                )
                # 진행 중 restore_job 두 건(최신 processing 이 나와야 함)
                old_job = uuid.uuid4()
                new_job = uuid.uuid4()
                await owner.execute(
                    "INSERT INTO pipeline_job (job_id, job_type, job_status, doc_lineage_key, doc_id, target_version_id, created_at)"
                    " VALUES ($1, 'restore', 'pending', 'ADM-REV-001', 'ADM-REV-001', $2, $3),"
                    "        ($4, 'restore', 'processing', 'ADM-REV-001', 'ADM-REV-001', $5, $6)",
                    old_job, v_rev_old, now - timedelta(minutes=10),
                    new_job, v_rev_cur, now - timedelta(minutes=1),
                )

                # expiring + unverified 문서(benchmark 팩 — 팩으로 거르지 않음을 검증)
                await _insert_doc(owner, "ADM-EXP-001", "종료예정 문서", pack="benchmark", dept="FIN",
                                  level="C", allowed=["ALL_EMP"])
                await _insert_ver(
                    owner, "ADM-EXP-001", "v1.0", "active",
                    head=_header("ADM-EXP-001", dept="FIN", chapter="ch02"),
                    end=today + timedelta(days=10), created_at=now - timedelta(days=250), current=True, uploaded=True,
                )

                # 22차 3-1 반려 이력 공개 범위 시험용 HR 소관 draft 4건: C(ALL_EMP), D(PUBLIC), B(HR), B(FIN), A(FIN)
                draft_cases = [
                    ("ADM-DRF-C", "C", ["ALL_EMP"], "C급 반려 사유", now - timedelta(minutes=50)),
                    ("ADM-DRF-D", "D", ["PUBLIC"], "D급 반려 사유", now - timedelta(minutes=40)),
                    ("ADM-DRF-BH", "B", ["HR"], "HR B급 반려 사유", now - timedelta(minutes=30)),
                    ("ADM-DRF-BF", "B", ["FIN"], "FIN 전용 B급 반려 사유", now - timedelta(minutes=20)),
                    ("ADM-DRF-AF", "A", ["FIN"], "FIN 전용 A급 반려 사유", now - timedelta(minutes=10)),
                ]
                draft_vids = {}
                for did, lvl, alw, reason, at in draft_cases:
                    await _insert_doc(owner, did, f"초안 {did}", pack="base", dept="HR", level=lvl, allowed=alw)
                    vid = await _insert_ver(owner, did, "v1.0", "rejected",
                                            head=_header(did, dept="HR", level=lvl, allowed=alw),
                                            created_at=at - timedelta(minutes=5))
                    draft_vids[did] = vid
                    await owner.execute(
                        "INSERT INTO auth_audit_log (action, actor_user_id, detail_json, created_at)"
                        " VALUES ('doc_reject', $1, $2::jsonb, $3)",
                        ADMIN_UID,
                        json.dumps({"doc_id": did, "version_id": str(vid), "reason": reason, "trace_id": "adm-seed"}),
                        at,
                    )

                # A급 검수 대기 문서(소관 HR, 열람 FIN)
                await _insert_doc(owner, "ADM-GRA-001", "기밀 검수 문서", pack="it_service", dept="HR",
                                  level="A", allowed=["FIN"], review_needed=True, review_reason="sensitive_dept")
                v_gra_pend = await _insert_ver(
                    owner, "ADM-GRA-001", "v1.0", "pending_review",
                    head=_header("ADM-GRA-001", dept="HR", allowed=["FIN"], level="A", review_reason="sensitive_dept"),
                    body="# 기밀 새 문서\n기밀 본문\n", created_at=now - timedelta(hours=1),
                )

                app = _make_app(app_pool)
                async with http(app) as client:
                    # 403 ROLE_REQUIRED 는 acl_denied 0건
                    audit_before = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'")
                    r403 = await client.get(DOCS, headers=_as("emp"))
                    assert r403.status_code == 403 and r403.json()["error"]["code"] == "ROLE_REQUIRED"
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'") == audit_before

                    # 3.1 view=all (ADMIN): 모든 팩 포함, doc_id 순
                    res_all = await client.get(DOCS, headers=_as("admin"))
                    assert res_all.status_code == 200
                    _assert_private_no_store(res_all)
                    all_ids = [d["doc_id"] for d in res_all.json()["documents"]]
                    assert {"ADM-REV-001", "ADM-EXP-001", "ADM-DRF-C", "ADM-GRA-001"} <= set(all_ids)
                    assert all_ids == sorted(all_ids)

                    # 3.1 q 특수문자(% _ \) 리터럴 검색 + 대소문자 무시 + >100자 422
                    res_q = await client.get(DOCS, params={"q": "100%_특수\\"}, headers=_as("admin"))
                    assert [d["doc_id"] for d in res_q.json()["documents"]] == ["ADM-REV-001"]
                    res_q2 = await client.get(DOCS, params={"q": "adm-exp-001"}, headers=_as("admin"))
                    assert [d["doc_id"] for d in res_q2.json()["documents"]] == ["ADM-EXP-001"]
                    assert (await client.get(DOCS, params={"q": "x" * 101}, headers=_as("admin"))).status_code == 422

                    # 3.1 view=review · expiring · unverified
                    res_rev = await client.get(DOCS, params={"view": "review"}, headers=_as("admin"))
                    assert [d["doc_id"] for d in res_rev.json()["documents"]] == ["ADM-REV-001"]  # 기본값에서 ADMIN 은 review_a 없음(12-31 사용자)
                    res_rev_chief = await client.get(DOCS, params={"view": "review"}, headers=_as("company_admin"))
                    assert [d["doc_id"] for d in res_rev_chief.json()["documents"]] == ["ADM-REV-001", "ADM-GRA-001"]
                    res_exp = await client.get(DOCS, params={"view": "expiring"}, headers=_as("admin"))
                    assert [d["doc_id"] for d in res_exp.json()["documents"]] == ["ADM-EXP-001"]
                    res_unv = await client.get(DOCS, params={"view": "unverified"}, headers=_as("admin"))
                    assert [d["doc_id"] for d in res_unv.json()["documents"]] == ["ADM-EXP-001"]

                    # 3.1 DEPT_MANAGER 는 dept_owner 쿼리를 무시하고 자기 주 부서만(겸직 FIN 안 봄!)
                    res_hr = await client.get(DOCS, params={"dept_owner": "FIN"}, headers=_as("hr_extra_fin"))
                    assert res_hr.status_code == 200
                    assert all(d["dept_owner"] == "HR" for d in res_hr.json()["documents"])
                    assert "ADM-REV-001" not in {d["doc_id"] for d in res_hr.json()["documents"]}

                    # 3.1 view=draft + 22차 3-1 반려 이력 공개 범위 (12-31 사용자: ADMIN 은 review_a 없어 못 보는 문서의 반려 사유 숨김, COMPANY_ADMIN 은 모두 봄)
                    res_drf_admin = await client.get(DOCS, params={"view": "draft"}, headers=_as("admin"))
                    assert [d["doc_id"] for d in res_drf_admin.json()["documents"] if d["last_rejection"] is not None] == ["ADM-DRF-D", "ADM-DRF-C"]
                    res_drf_chief = await client.get(DOCS, params={"view": "draft"}, headers=_as("company_admin"))
                    assert [d["doc_id"] for d in res_drf_chief.json()["documents"]] == [
                        "ADM-DRF-AF", "ADM-DRF-BF", "ADM-DRF-BH", "ADM-DRF-D", "ADM-DRF-C"
                    ]
                    assert all(d["last_rejection"] is not None for d in res_drf_chief.json()["documents"])

                    res_drf_hr = await client.get(DOCS, params={"view": "draft"}, headers=_as("hr"))
                    by_id = {d["doc_id"]: d["last_rejection"] for d in res_drf_hr.json()["documents"]}
                    assert by_id["ADM-DRF-C"]["reason"] == "C급 반려 사유"
                    assert by_id["ADM-DRF-D"]["reason"] == "D급 반려 사유"
                    assert by_id["ADM-DRF-BH"]["reason"] == "HR B급 반려 사유"
                    assert set(by_id) == {"ADM-DRF-C", "ADM-DRF-D", "ADM-DRF-BH"}  # 소관이어도 열람 부서에 없는 B급 · A급은 목록에 없음(19차 39줄)

                    # 3.2 상세: 버전 정렬(v1.10 > v1.2 > v1.1 > v1.0), has_chunks(두 표), pii_purged, superseded, restore_job
                    res_det = await client.get(f"{DOCS}/ADM-REV-001", headers=_as("fin"))
                    assert res_det.status_code == 200
                    _assert_private_no_store(res_det)
                    det = res_det.json()
                    assert [v["doc_version"] for v in det["versions"]] == ["v1.10", "v1.2", "v1.1", "v1.0"]
                    vmap = {v["doc_version"]: v for v in det["versions"]}
                    assert vmap["v1.10"]["has_chunks"] is True   # chunk_history
                    assert vmap["v1.1"]["has_chunks"] is True    # chunk
                    assert vmap["v1.0"]["has_chunks"] is False and vmap["v1.0"]["pii_purged"] is True
                    assert vmap["v1.2"]["rejection"] == {"reason": None, "superseded": True}
                    assert det["restore_job"] == {"job_id": str(new_job), "state": "processing"}

                    # 분기를 떼면 그때 만든 판의 반려는 "밀려남"이 아니라 "옮겨짐". 누가 반려했는지는 여기서 모름
                    async def rejections(doc_id):
                        versions = (await client.get(f"{DOCS}/{doc_id}", headers=_as("admin"))).json()["versions"]
                        return [v["rejection"] for v in versions if v["version_status"] == "rejected"]
                    before = await rejections("ADM-DRF-C")
                    assert [r["reason"] for r in before] == ["C급 반려 사유"] and before[0]["rejected_by"]
                    oldest, bound = await owner.fetchrow(
                        "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) FROM auth_audit_log a JOIN pg_class c ON c.oid = a.tableoid"
                        " WHERE a.action = 'doc_reject' AND a.detail_json->>'doc_id' = 'ADM-DRF-C' LIMIT 1")
                    made = await owner.fetchval("SELECT created_at FROM document_version WHERE doc_id = 'ADM-DRF-C' AND version_status = 'rejected'")
                    set_made = "UPDATE document_version SET created_at = $1 WHERE doc_id = 'ADM-DRF-C'"
                    await owner.execute(set_made, datetime(2020, 1, 1, tzinfo=UTC))
                    assert await rejections("ADM-DRF-C") == before
                    await owner.execute(f"ALTER TABLE auth_audit_log DETACH PARTITION {oldest}")
                    assert await rejections("ADM-DRF-C") == [{"reason": None, "archived": True}]
                    await owner.execute(f"ALTER TABLE auth_audit_log ATTACH PARTITION {oldest} {bound}")
                    await owner.execute(set_made, made)

                    # 3.2 상세: 부서 관리자 소관 밖 404, 22차 3-1(C급 보임 / 열람 부서에 없는 B급 404 와 감사)
                    assert (await client.get(f"{DOCS}/ADM-REV-001", headers=_as("hr"))).status_code == 404
                    det_c = (await client.get(f"{DOCS}/ADM-DRF-C", headers=_as("hr"))).json()
                    assert det_c["versions"][0]["rejection"]["reason"] == "C급 반려 사유"
                    assert det_c["versions"][0]["rejection"]["rejected_by"] == "김전사"
                    assert (await client.get(f"{DOCS}/ADM-DRF-BF", headers=_as("hr"))).status_code == 404
                    await later.drain()
                    assert await owner.fetchval("SELECT detail_json->>'reason' FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ADM-DRF-BF'") == "dept_forbidden"

                    # 3.3 변경점: 개정 판 diff + 비-pending 409 REVIEW_VERSION_CHANGED
                    res_diff = await client.get(f"{DOCS}/ADM-REV-001/versions/{v_rev_pend}/diff", headers=_as("fin"))
                    assert res_diff.status_code == 200
                    _assert_private_no_store(res_diff)
                    dj = res_diff.json()
                    assert dj["base"] == {"version_id": str(v_rev_cur), "doc_version": "v1.1"}
                    assert dj["target"] == {"version_id": str(v_rev_pend), "doc_version": "v1.10"}
                    assert dj["frontmatter"]["review_reason"] == "low_confidence"
                    assert [(h["op"], h["text"]) for h in dj["hunks"]] == [
                        ("equal", "# 규정\n"),
                        ("delete", "기존 30일 이내입니다.\n"),
                        ("insert", "개정 20일 이내입니다.\n"),
                    ]
                    r409 = await client.get(f"{DOCS}/ADM-REV-001/versions/{v_rev_cur}/diff", headers=_as("fin"))
                    assert r409.status_code == 409
                    assert r409.json()["error"]["code"] == "REVIEW_VERSION_CHANGED"
                    assert r409.json()["error"]["detail"] == {"version_status": "active"}

                    # 3.3 A급: ADMIN(review_a 없음) → 404, COMPANY_ADMIN → 200(새 문서 insert 1건) + doc_view(via=review_diff)
                    assert (await client.get(f"{DOCS}/ADM-GRA-001/versions/{v_gra_pend}/diff", headers=_as("admin"))).status_code == 404
                    res_gra_admin = await client.get(f"{DOCS}/ADM-GRA-001/versions/{v_gra_pend}/diff", headers=_as("company_admin"))
                    assert res_gra_admin.status_code == 200
                    assert res_gra_admin.json()["base"] is None
                    assert res_gra_admin.json()["hunks"] == [{"op": "insert", "text": "# 기밀 새 문서\n기밀 본문\n"}]
                    await later.drain()
                    dv_row = await owner.fetchrow(
                        "SELECT actor_user_id, detail_json::text AS d FROM auth_audit_log"
                        " WHERE action = 'doc_view' AND detail_json->>'doc_id' = 'ADM-GRA-001'"
                    )
                    assert dv_row is not None and dv_row["actor_user_id"] == ADMIN_UID
                    assert json.loads(dv_row["d"])["via"] == "review_diff"
                    assert json.loads(dv_row["d"])["security_level"] == "A"

                    # 3.3 A급: DEPT_MANAGER 소관이지만 allowed_depts 밖 → 404 + acl_denied(via=review, grade_a_denied)
                    res_gra_hr = await client.get(f"{DOCS}/ADM-GRA-001/versions/{v_gra_pend}/diff", headers=_as("hr"))
                    assert res_gra_hr.status_code == 404
                    await later.drain()
                    ad_row = await owner.fetchrow(
                        "SELECT detail_json::text AS d FROM auth_audit_log"
                        " WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ADM-GRA-001'"
                    )
                    assert ad_row is not None
                    ad = json.loads(ad_row["d"])
                    assert (ad["via"], ad["reason"], ad["actor_role"]) == ("review", "grade_a_denied", "dept_manager")

                    # 3.3 A급: 소관(HR) + 겸직(FIN)이 allowed_depts 에 들면 200
                    res_gra_ok = await client.get(f"{DOCS}/ADM-GRA-001/versions/{v_gra_pend}/diff", headers=_as("hr_extra_fin"))
                    assert res_gra_ok.status_code == 200

    asyncio.run(run())


# --- 2. 반려 · 버림 · 급히 내리기(→ 대조) · 연장 · 종료 · 담당자 확인(→ 게시) · 기간 만료 직후 ----------------


def test_direct_lifecycle_writes_reconcile_and_verify_as_real_rag_app():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)
            today = today_kst()
            now = datetime.now(KST)

            async with role_pool(db, "rag_app") as app_pool, role_pool(db, "rag_pipeline") as pipe_pool:
                # 4.2 + 4.3 새 문서 검수 대기 → 반려(연락처 가림 + review_task 닫기) → 버림 → 중복 버림 409
                await _insert_doc(owner, "ACT-NEW-001", "신규 초안", dept="FIN", level="B", allowed=["FIN"],
                                  review_needed=True, review_reason="low_confidence")
                v_new = await _insert_ver(
                    owner, "ACT-NEW-001", "v1.0", "pending_review",
                    head=_header("ACT-NEW-001", dept="FIN", allowed=["FIN"], level="B", review_reason="low_confidence"),
                    content_hash="b" * 64,
                )

                # A급 반려 시험(HR 소관, FIN 허용)
                await _insert_doc(owner, "ACT-GRA-001", "기밀 반려", dept="HR", level="A", allowed=["FIN"],
                                  review_needed=True, review_reason="sensitive_dept")
                v_gra = await _insert_ver(
                    owner, "ACT-GRA-001", "v1.0", "pending_review",
                    head=_header("ACT-GRA-001", dept="HR", allowed=["FIN"], level="A", review_reason="sensitive_dept"),
                )

                # 5.1 급히 내리기 + 내리기 대조 + 검수 대기 판 유지
                await _insert_doc(owner, "ACT-UNP-001", "급히 내릴 규정", dept="FIN", level="C", allowed=["ALL_EMP"],
                                  review_needed=True, review_reason="low_confidence")
                v_unp_cur = await _insert_ver(
                    owner, "ACT-UNP-001", "v1.0", "active",
                    body="# 급히내리기표지\n고유표지단어알파\n", current=True, chunk_table="chunk",
                )
                await _insert_ver(
                    owner, "ACT-UNP-001", "v1.1", "pending_review",
                    head=_header("ACT-UNP-001", dept="FIN", review_reason="low_confidence"),
                    chunk_table="chunk_history",
                )

                # 5.2 연장 + 5.3 종료 + 5.4 담당자 확인(열린 quarterly_overdue review_task + 검수 대기 반려 뒤 복원)
                await _insert_doc(owner, "ACT-LIFE-001", "연장 종료 확인", dept="FIN", level="C", allowed=["ALL_EMP"],
                                  review_needed=True, review_reason="low_confidence",
                                  last_verified_at=now - timedelta(days=250))
                await _insert_ver(
                    owner, "ACT-LIFE-001", "v1.0", "active",
                    head=_header("ACT-LIFE-001", dept="FIN", chapter="ch02"),
                    end=today + timedelta(days=20), created_at=now - timedelta(days=250), current=True,
                )
                v_life_pend = await _insert_ver(
                    owner, "ACT-LIFE-001", "v1.1", "pending_review",
                    head=_header("ACT-LIFE-001", dept="FIN", review_reason="low_confidence"),
                )
                await owner.execute(
                    "INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, status)"
                    " VALUES ('quarterly_overdue', 'document', 'ACT-LIFE-001', 'FIN', 'pending')"
                )

                # 기간 만료 직후(00:05 전 단일 active 판, effective_to = yesterday)
                await _insert_doc(owner, "ACT-EXP-001", "만료 직후 단일판", dept="FIN", level="C", allowed=["ALL_EMP"])
                await _insert_ver(
                    owner, "ACT-EXP-001", "v1.0", "active",
                    end=today - timedelta(days=1), current=True,
                )

                app = _make_app(app_pool)
                async with http(app) as client:
                    # 4.2 치명 PII → 400 + error.issues, 상태 무변경
                    r_pii = await client.post(
                        f"{DOCS}/ACT-NEW-001/versions/{v_new}/reject",
                        json={"reason": "주민번호 900101-1234567 확인 필요"},
                        headers=_as("fin"),
                    )
                    assert r_pii.status_code == 400 and r_pii.json()["error"]["code"] == "VALIDATION_FAILED"
                    assert r_pii.json()["error"]["issues"] == ["DATA:PII_IN_REASON:resident_registration_number"]
                    assert await owner.fetchval("SELECT version_status FROM document_version WHERE version_id = $1", v_new) == "pending_review"

                    # 4.2 연락처 PII → 200 + warnings + 마스킹 + review_task 닫힘 + content_hash 감사
                    r_rej = await client.post(
                        f"{DOCS}/ACT-NEW-001/versions/{v_new}/reject",
                        json={"reason": "담당자 010-1234-5678 에게 확인"},
                        headers=_as("fin"),
                    )
                    assert r_rej.status_code == 200
                    _assert_private_no_store(r_rej)
                    rj = r_rej.json()
                    assert rj["state"] == "draft" and rj["review_reason"] is None and rj["warnings"] == ["WARN:PII_IN_REASON"]
                    task_row = await owner.fetchrow("SELECT status, decided_by, decision_note FROM review_task WHERE target_id = $1", str(v_new))
                    assert task_row["status"] == "rejected" and task_row["decided_by"] == FIN and task_row["decision_note"] is None  # 사유는 아래 감사에만
                    rej_audit = json.loads(await owner.fetchval(
                        "SELECT detail_json::text FROM auth_audit_log WHERE action = 'doc_reject' AND detail_json->>'doc_id' = 'ACT-NEW-001'"
                    ))
                    assert rej_audit["content_hash"] == "b" * 64 and rej_audit["reason"] == "담당자 ●●●-●●●●-●●●● 에게 확인"

                    # 4.2 중복 반려 → 409 REVIEW_VERSION_CHANGED
                    r_rej2 = await client.post(
                        f"{DOCS}/ACT-NEW-001/versions/{v_new}/reject",
                        json={"reason": "다시 반려"},
                        headers=_as("fin"),
                    )
                    assert r_rej2.status_code == 409 and r_rej2.json()["error"]["code"] == "REVIEW_VERSION_CHANGED"
                    assert r_rej2.json()["error"]["detail"] == {"version_status": "rejected"}

                    # 4.2 A급: 비열람 DEPT_MANAGER · ADMIN → 404 + acl_denied, COMPANY_ADMIN → 200
                    assert (await client.post(f"{DOCS}/ACT-GRA-001/versions/{v_gra}/reject",
                                              json={"reason": "권한 없음"}, headers=_as("hr"))).status_code == 404
                    await later.drain()
                    assert await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ACT-GRA-001'"
                    ) == 1
                    assert (await client.post(f"{DOCS}/ACT-GRA-001/versions/{v_gra}/reject",
                                              json={"reason": "권한 없음"}, headers=_as("admin"))).status_code == 404
                    assert (await client.post(f"{DOCS}/ACT-GRA-001/versions/{v_gra}/reject",
                                              json={"reason": "관리자 반려"}, headers=_as("company_admin"))).status_code == 200

                    # 4.3 draft 버림 → 200, 이미 버린 문서 다시 버림 → 409 NOT_DRAFT
                    r_ab = await client.post(f"{DOCS}/ACT-NEW-001/abandon", json={"reason": "통합됨"}, headers=_as("fin"))
                    assert r_ab.status_code == 200 and r_ab.json()["state"] == "abandoned" and r_ab.json()["abandoned_at"] is not None
                    r_ab2 = await client.post(f"{DOCS}/ACT-NEW-001/abandon", json={}, headers=_as("fin"))
                    assert r_ab2.status_code == 409 and r_ab2.json()["error"]["detail"] == {"reason": "NOT_DRAFT"}

                    # 5.1 급히 내리기 → 내리기 전에는 검색됨, 내린 직후 즉시 검색 0건 + pending 유지 + 내리기 대조가 chunk_history 로 이동
                    kw = PgKeywordIndex(app_pool)
                    flt = access_filter(default_reader(_ctx(FIN, "DEPT_MANAGER", "FIN")), ["base", "it_service"], today, gate=Gate.READ)
                    tok_q = tsv_source("", "", "고유표지단어알파")
                    before_hits = await kw.search(flt, tok_q, 10)
                    assert [h.doc_id for h in before_hits] == ["ACT-UNP-001"]
                    r_unp = await client.post(f"{DOCS}/ACT-UNP-001/unpublish", json={"reason": "오기 발견"}, headers=_as("fin"))
                    assert r_unp.status_code == 200
                    uj = r_unp.json()
                    assert uj["state"] == "unpublished" and uj["current"] is None and uj["pending"] is not None
                    assert uj["review_reason"] == "low_confidence"
                    # 검색 즉시 제외 확인
                    hits = await kw.search(flt, tok_q, 10)
                    assert hits == []
                    # 내리기 대조 실행 → chunk 0, chunk_history 1
                    assert await owner.fetchval("SELECT count(*) FROM chunk WHERE version_id = $1", v_unp_cur) == 1
                    moved = await reconcile_noncurrent_chunks(pipe_pool)
                    assert moved >= 1
                    assert await owner.fetchval("SELECT count(*) FROM chunk WHERE version_id = $1", v_unp_cur) == 0
                    assert await owner.fetchval("SELECT count(*) FROM chunk_history WHERE version_id = $1", v_unp_cur) == 1
                    # 현행 없는 문서 재내리기 → 409 NO_CURRENT
                    r_unp2 = await client.post(f"{DOCS}/ACT-UNP-001/unpublish", json={"reason": "중복"}, headers=_as("fin"))
                    assert r_unp2.status_code == 409 and r_unp2.json()["error"]["detail"] == {"reason": "NO_CURRENT"}

                    # 5.2 연장: 과거 날짜 422, 새 날짜 200, 같은 날짜 무변경 200 + 감사 0건, null 200
                    r_past = await client.post(f"{DOCS}/ACT-LIFE-001/extend",
                                               json={"effective_to": (today - timedelta(days=1)).isoformat()}, headers=_as("fin"))
                    assert r_past.status_code == 422
                    new_end = (today + timedelta(days=90)).isoformat()
                    r_ext = await client.post(f"{DOCS}/ACT-LIFE-001/extend", json={"effective_to": new_end}, headers=_as("fin"))
                    assert r_ext.status_code == 200 and r_ext.json()["current"]["effective_to"] == new_end
                    ext_audits = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_extend'")
                    assert ext_audits == 1
                    r_ext_noop = await client.post(f"{DOCS}/ACT-LIFE-001/extend", json={"effective_to": new_end}, headers=_as("fin"))
                    assert r_ext_noop.status_code == 200
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_extend'") == 1
                    r_ext_null = await client.post(f"{DOCS}/ACT-LIFE-001/extend", json={"effective_to": None}, headers=_as("fin"))
                    assert r_ext_null.status_code == 200 and r_ext_null.json()["current"]["effective_to"] is None

                    # 5.3 종료: 본문 없음 허용 → effective_to=today + 감사, 같은 날 중복 → 200 + 감사 0건
                    r_exp = await client.post(f"{DOCS}/ACT-LIFE-001/expire", headers=_as("fin"))
                    assert r_exp.status_code == 200 and r_exp.json()["current"]["effective_to"] == today.isoformat()
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_expire'") == 1
                    r_exp_noop = await client.post(f"{DOCS}/ACT-LIFE-001/expire", json={"reason": "중복"}, headers=_as("fin"))
                    assert r_exp_noop.status_code == 200
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_expire'") == 1

                    # 5.4 전 4.2 반려: 열린 quarterly_overdue 가 남아 있으면 review_reason 이 quarterly_overdue 로 복원
                    r_life_rej = await client.post(
                        f"{DOCS}/ACT-LIFE-001/versions/{v_life_pend}/reject",
                        json={"reason": "개정안 보완 필요"},
                        headers=_as("fin"),
                    )
                    assert r_life_rej.status_code == 200 and r_life_rej.json()["review_reason"] == "quarterly_overdue"

                    # 5.4 담당자 확인 → review_task 닫힘 → 다음 게시에도 분기 점검 표시가 다시 켜지지 않음
                    r_ver = await client.post(f"{DOCS}/ACT-LIFE-001/verify", headers=_as("fin"))
                    assert r_ver.status_code == 200
                    vj = r_ver.json()
                    assert vj["flags"]["unverified"] is False and vj["review_reason"] is None
                    assert await owner.fetchval(
                        "SELECT status FROM review_task WHERE task_type = 'quarterly_overdue' AND target_id = 'ACT-LIFE-001'"
                    ) == "approved"
                    async with pipe_pool.acquire() as pconn, pconn.transaction():  # 워커가 다시 계산해도 같음
                        await refresh_flags(pconn, "ACT-LIFE-001")
                    after_pub = await owner.fetchrow(
                        "SELECT is_admin_review_needed, review_reason FROM document WHERE doc_id = 'ACT-LIFE-001'"
                    )
                    assert (after_pub["is_admin_review_needed"], after_pub["review_reason"]) == (False, None)

                    # 기간 만료 직후(00:05 전): state == unpublished, 5.2 연장 409 NO_CURRENT
                    det_exp = await client.get(f"{DOCS}/ACT-EXP-001", headers=_as("fin"))
                    assert det_exp.status_code == 200 and det_exp.json()["state"] == "unpublished" and det_exp.json()["current"] is None
                    r_exp_ext = await client.post(f"{DOCS}/ACT-EXP-001/extend",
                                                  json={"effective_to": (today + timedelta(days=30)).isoformat()}, headers=_as("fin"))
                    assert r_exp_ext.status_code == 409 and r_exp_ext.json()["error"]["detail"] == {"reason": "NO_CURRENT"}

    asyncio.run(run())


# --- 3. 열람 값 변경(7.1) · 되돌리기(7.2) · 존재 공개(7.3) + 트리거 + ROLLBACK_INVALID ------------------------


def test_acl_rollback_discoverable_and_triggers_as_real_rag_app():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)

            async with role_pool(db, "rag_app") as app_pool:
                # 테스트용 임시 부서(나중에 비활성화해서 ROLLBACK_INVALID 확인)
                await owner.execute(
                    "INSERT INTO department (dept_code, default_name, layer_group, is_active)"
                    " VALUES ('TEMP_TF', '임시TF', 'tf', TRUE)"
                )
                await _insert_doc(owner, "ACL-DOC-001", "열람 변경 시험", dept="FIN", level="B", allowed=["FIN"], discoverable=True)
                v1 = await _insert_ver(owner, "ACL-DOC-001", "v1.0", "active", current=True)
                await owner.execute(
                    "INSERT INTO ontology_concept (concept_id, canonical_term, description, knowledge_pack,"
                    " dept_owner, source_doc_id, security_level, allowed_depts, status, is_active)"
                    " VALUES ('CON-ACL-001', '열람시험개념', '설명', 'it_service', 'FIN', 'ACL-DOC-001', 'B', ARRAY['FIN'], 'approved', TRUE)"
                )
                await owner.execute(
                    "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,"
                    " source_doc_id, evidence_version_id, security_level, allowed_depts, status, is_active)"
                    " VALUES ('precedes', 'ACL-DOC-001', 'A', 'ACL-DOC-001', 'B', 'ACL-DOC-001', $1, 'B', ARRAY['FIN'], 'approved', TRUE)",
                    v1,
                )

                await _insert_doc(owner, "ACL-DOC-002", "C급 문서", dept="FIN", level="C", allowed=["ALL_EMP"])
                await _insert_ver(owner, "ACL-DOC-002", "v1.0", "active", current=True)

                app = _make_app(app_pool)
                async with http(app) as client:
                    # 7.3 존재 공개는 기본으로 시스템 관리자만(22차 78줄). 회사가 부서 관리자에게 여는 것은 test_document_permissions
                    assert (await client.put(f"{DOCS}/ACL-DOC-001/discoverable", json={"is_discoverable": False}, headers=_as("fin"))).status_code == 403
                    # 7.3 비-B급은 false 여도 먼저 409 NOT_GRADE_B
                    r_notb = await client.put(f"{DOCS}/ACL-DOC-002/discoverable", json={"is_discoverable": False}, headers=_as("admin"))
                    assert r_notb.status_code == 409 and r_notb.json()["error"]["detail"] == {"reason": "NOT_GRADE_B"}

                    # 7.3 B급 같은 값(true) 무변경 200 + 감사 0건
                    acl_audits_0 = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_acl_update'")
                    r_d_noop = await client.put(f"{DOCS}/ACL-DOC-001/discoverable", json={"is_discoverable": True}, headers=_as("admin"))
                    assert r_d_noop.status_code == 200
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_acl_update'") == acl_audits_0

                    # 7.3 B급 true → false (나중에 A급 승격 후 이 로그 되돌리기 → 409 ROLLBACK_INVALID 확인용)
                    r_d_off = await client.put(f"{DOCS}/ACL-DOC-001/discoverable", json={"is_discoverable": False}, headers=_as("admin"))
                    assert r_d_off.status_code == 200 and r_d_off.json()["is_discoverable"] is False
                    disc_off_log_id = await owner.fetchval(
                        "SELECT log_id FROM auth_audit_log WHERE action = 'doc_acl_update' ORDER BY created_at DESC LIMIT 1"
                    )
                    # 다시 true 로 복구
                    assert (await client.put(f"{DOCS}/ACL-DOC-001/discoverable", json={"is_discoverable": True}, headers=_as("admin"))).status_code == 200

                    # 7.1 입력 오류(빈 본문, 등급만 보냄, 짝 불일치, 비활성/없는 부서) → 422
                    assert (await client.patch(f"{DOCS}/ACL-DOC-001/acl", json={}, headers=_as("admin"))).status_code == 422
                    assert (await client.patch(f"{DOCS}/ACL-DOC-001/acl", json={"security_level": "C"}, headers=_as("admin"))).status_code == 422
                    assert (await client.patch(f"{DOCS}/ACL-DOC-001/acl", json={"security_level": "C", "allowed_depts": ["HR"]}, headers=_as("admin"))).status_code == 422
                    assert (await client.patch(f"{DOCS}/ACL-DOC-001/acl", json={"dept_owner": "NO_SUCH"}, headers=_as("admin"))).status_code == 422

                    # 7.1 B(is_discoverable=True) → C(ALL_EMP) + dept_owner TEMP_TF: COMMON ADMIN 은 자기에게 열리게 바꾸기라 403 + acl_denied(role_required) 1줄(결정 17), 일반 규칙 거절(fin)은 0줄, COMPANY_ADMIN 은 200
                    acl_denied_before = await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ACL-DOC-001'"
                    )
                    assert (await client.patch(
                        f"{DOCS}/ACL-DOC-001/acl",
                        json={"security_level": "C", "allowed_depts": ["ALL_EMP"], "dept_owner": "TEMP_TF", "reason": "전사 확대"},
                        headers=_as("admin"),
                    )).status_code == 403
                    await later.drain()
                    denied_rows = await owner.fetch(
                        "SELECT detail_json::text AS d FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ACL-DOC-001'"
                    )
                    assert len(denied_rows) == acl_denied_before + 1
                    last_denied = json.loads(denied_rows[-1]["d"])
                    assert (last_denied["via"], last_denied["reason"]) == ("acl", "role_required")
                    # 보통의 role_required(보이는 문서에 update_acl 규칙 없음)는 acl_denied 0줄
                    assert (await client.patch(
                        f"{DOCS}/ACL-DOC-001/acl",
                        json={"security_level": "B", "allowed_depts": ["FIN", "LGL"]},
                        headers=_as("fin"),
                    )).status_code == 403
                    await later.drain()
                    assert await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ACL-DOC-001'"
                    ) == acl_denied_before + 1
                    r_to_c = await client.patch(
                        f"{DOCS}/ACL-DOC-001/acl",
                        json={"security_level": "C", "allowed_depts": ["ALL_EMP"], "dept_owner": "TEMP_TF", "reason": "전사 확대"},
                        headers=_as("company_admin"),
                    )
                    assert r_to_c.status_code == 200
                    cj = r_to_c.json()
                    assert (cj["security_level"], cj["allowed_depts"], cj["dept_owner"], cj["is_discoverable"]) == ("C", ["ALL_EMP"], "TEMP_TF", False)
                    assert cj["audit_log_id"] is not None
                    log_to_c = cj["audit_log_id"]
                    # 소관 이전 확인: FIN 부서 관리자 이제 404
                    assert (await client.get(f"{DOCS}/ACL-DOC-001", headers=_as("fin"))).status_code == 404
                    # 트리거가 ontology_concept · knowledge_assertion 을 C/ALL_EMP 로 전파
                    assert await owner.fetchval("SELECT security_level FROM ontology_concept WHERE concept_id = 'CON-ACL-001'") == "C"
                    assert await owner.fetchval("SELECT security_level FROM knowledge_assertion WHERE source_doc_id = 'ACL-DOC-001'") == "C"

                    # 7.1 같은 값 무변경 → 200, audit_log_id=None, 감사 0건
                    before_cnt = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_acl_update'")
                    r_noop = await client.patch(
                        f"{DOCS}/ACL-DOC-001/acl",
                        json={"security_level": "C", "allowed_depts": ["ALL_EMP"], "dept_owner": "TEMP_TF"},
                        headers=_as("admin"),
                    )
                    assert r_noop.status_code == 200 and r_noop.json()["audit_log_id"] is None
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_acl_update'") == before_cnt

                    # 7.1 A급 승격 + dept_owner HR → DB 트리거가 ontology_concept · knowledge_assertion 을 비활성화!
                    r_to_a = await client.patch(
                        f"{DOCS}/ACL-DOC-001/acl",
                        json={"security_level": "A", "allowed_depts": ["HR"], "dept_owner": "HR"},
                        headers=_as("admin"),
                    )
                    assert r_to_a.status_code == 200 and r_to_a.json()["security_level"] == "A"
                    log_to_a = r_to_a.json()["audit_log_id"]
                    assert await owner.fetchval("SELECT is_active FROM ontology_concept WHERE concept_id = 'CON-ACL-001'") is False
                    assert await owner.fetchval("SELECT is_active FROM knowledge_assertion WHERE source_doc_id = 'ACL-DOC-001'") is False

                    # 7.2 ROLLBACK_INVALID ①: disc_off_log(before={is_discoverable:true}) 를 지금 A급 문서에 되돌림 → 409 ROLLBACK_INVALID(500 아님)
                    r_inv1 = await client.post(
                        f"{DOCS}/ACL-DOC-001/acl/rollback",
                        json={"log_id": str(disc_off_log_id)},
                        headers=_as("admin"),
                    )
                    assert r_inv1.status_code == 409 and r_inv1.json()["error"]["detail"] == {"reason": "ROLLBACK_INVALID"}

                    # 7.2 ROLLBACK_INVALID ②: TEMP_TF 비활성화 뒤 log_to_a(before={dept_owner: TEMP_TF, ...}) 되돌림 → 409 ROLLBACK_INVALID
                    await owner.execute("UPDATE department SET is_active = FALSE WHERE dept_code = 'TEMP_TF'")
                    r_inv2 = await client.post(
                        f"{DOCS}/ACL-DOC-001/acl/rollback",
                        json={"log_id": log_to_a},
                        headers=_as("admin"),
                    )
                    assert r_inv2.status_code == 409 and r_inv2.json()["error"]["detail"] == {"reason": "ROLLBACK_INVALID"}

                    # 7.2 정상 되돌리기: log_to_c(before={security_level:B, allowed_depts:[FIN], dept_owner:FIN, is_discoverable:True})
                    r_rb = await client.post(
                        f"{DOCS}/ACL-DOC-001/acl/rollback",
                        json={"log_id": log_to_c, "reason": "담당자 010-9876-5432 원복 요청"},
                        headers=_as("admin"),
                    )
                    assert r_rb.status_code == 200
                    rbj = r_rb.json()
                    assert (rbj["security_level"], rbj["allowed_depts"], rbj["dept_owner"], rbj["is_discoverable"]) == ("B", ["FIN"], "FIN", True)
                    assert rbj["audit_log_id"] is not None and rbj["warnings"] == ["WARN:PII_IN_REASON"]
                    rb_log_id = rbj["audit_log_id"]

                    # 7.2 같은 값 무변경 되돌리기 → 200, audit_log_id=None, 감사 0건
                    rb_cnt = await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_acl_rollback'")
                    r_rb_noop = await client.post(
                        f"{DOCS}/ACL-DOC-001/acl/rollback",
                        json={"log_id": log_to_c},
                        headers=_as("admin"),
                    )
                    assert r_rb_noop.status_code == 200 and r_rb_noop.json()["audit_log_id"] is None
                    assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_acl_rollback'") == rb_cnt

                    # 7.2 doc_acl_rollback 기록 자체를 다시 되돌리기(B/FIN → A/HR)
                    r_rb2 = await client.post(
                        f"{DOCS}/ACL-DOC-001/acl/rollback",
                        json={"log_id": rb_log_id},
                        headers=_as("admin"),
                    )
                    assert r_rb2.status_code == 200 and r_rb2.json()["security_level"] == "A" and r_rb2.json()["dept_owner"] == "HR"

                    # 없는 log_id → 404, 다른 문서의 log_id → 422, 비-ACL 감사(doc_verify) → 422
                    assert (await client.post(f"{DOCS}/ACL-DOC-001/acl/rollback",
                                              json={"log_id": str(uuid.uuid4())}, headers=_as("admin"))).status_code == 404
                    assert (await client.post(f"{DOCS}/ACL-DOC-002/acl/rollback",
                                              json={"log_id": log_to_c}, headers=_as("admin"))).status_code == 422
                    assert (await client.post(f"{DOCS}/ACL-DOC-002/verify", headers=_as("fin"))).status_code == 200
                    verify_log_id = await owner.fetchval(
                        "SELECT log_id FROM auth_audit_log WHERE action = 'doc_verify' AND detail_json->>'doc_id' = 'ACL-DOC-002' LIMIT 1"
                    )
                    assert (await client.post(f"{DOCS}/ACL-DOC-002/acl/rollback",
                                              json={"log_id": str(verify_log_id)}, headers=_as("admin"))).status_code == 422

                    # P3-1 회귀: detail_json 이 JSON 객체(dict)가 아닌 감사 기록이어도 500 이 아니라 422
                    non_dict_log_id = await owner.fetchval(
                        "INSERT INTO auth_audit_log (action, actor_user_id, detail_json)"
                        " VALUES ('doc_acl_update', $1, '[]'::jsonb) RETURNING log_id",
                        ADMIN_UID,
                    )
                    r_nondict = await client.post(
                        f"{DOCS}/ACL-DOC-002/acl/rollback",
                        json={"log_id": str(non_dict_log_id)},
                        headers=_as("admin"),
                    )
                    assert r_nondict.status_code == 422 and r_nondict.json()["error"]["code"] == "VALIDATION_FAILED"

                    # P2-1 회귀: C/A/D → B 변경 기록(before 에 is_discoverable 키 없음) 뒤 7.3 으로 켠 상태에서 7.2 되돌리기 → 200 + is_discoverable=false
                    for start_level, start_depts in (("C", ["ALL_EMP"]), ("A", ["FIN"]), ("D", ["PUBLIC"])):
                        r_prep = await client.patch(
                            f"{DOCS}/ACL-DOC-002/acl",
                            json={"security_level": start_level, "allowed_depts": start_depts},
                            headers=_as("company_admin"),
                        )
                        assert r_prep.status_code == 200 and r_prep.json()["is_discoverable"] is False

                        r_to_b = await client.patch(
                            f"{DOCS}/ACL-DOC-002/acl",
                            json={"security_level": "B", "allowed_depts": ["FIN"]},
                            headers=_as("admin"),
                        )
                        assert r_to_b.status_code == 200
                        log_to_b = r_to_b.json()["audit_log_id"]
                        to_b_detail = json.loads(await owner.fetchval(
                            "SELECT detail_json::text FROM auth_audit_log WHERE log_id = $1", uuid.UUID(log_to_b)
                        ))
                        assert "is_discoverable" not in to_b_detail["before"]

                        r_on = await client.put(
                            f"{DOCS}/ACL-DOC-002/discoverable",
                            json={"is_discoverable": True},
                            headers=_as("admin"),
                        )
                        assert r_on.status_code == 200 and r_on.json()["is_discoverable"] is True

                        r_back = await client.post(
                            f"{DOCS}/ACL-DOC-002/acl/rollback",
                            json={"log_id": log_to_b},
                            headers=_as("company_admin"),
                        )
                        assert r_back.status_code == 200, (start_level, r_back.text)
                        bj = r_back.json()
                        assert (bj["security_level"], bj["allowed_depts"], bj["is_discoverable"]) == (start_level, start_depts, False)
                        assert bj["audit_log_id"] is not None
                        back_detail = json.loads(await owner.fetchval(
                            "SELECT detail_json::text FROM auth_audit_log WHERE log_id = $1", uuid.UUID(bj["audit_log_id"])
                        ))
                        assert back_detail["before"]["is_discoverable"] is True
                        assert back_detail["after"]["is_discoverable"] is False

    asyncio.run(run())


# --- 4. 22차 1-1 감사 실패(SQL 500 롤백 · 연결 503 롤백 · diff doc_view 실패 200) + 동시성 FOR UPDATE -------


def test_audit_failure_rollback_and_concurrency_for_update(monkeypatch, caplog):
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)
            today = today_kst()

            async with role_pool(db, "rag_app") as app_pool:
                await _insert_doc(owner, "ERR-DOC-001", "감사 실패 롤백 시험", dept="FIN", level="B", allowed=["FIN"], discoverable=False)
                await _insert_ver(owner, "ERR-DOC-001", "v1.0", "active", end=today + timedelta(days=30), current=True)

                await _insert_doc(owner, "ERR-GRA-001", "A급 diff 감사 실패", dept="HR", level="A", allowed=["FIN"],
                                  review_needed=True, review_reason="sensitive_dept")
                v_gra = await _insert_ver(
                    owner, "ERR-GRA-001", "v1.0", "pending_review",
                    head=_header("ERR-GRA-001", dept="HR", allowed=["FIN"], level="A", review_reason="sensitive_dept"),
                )

                await _insert_doc(owner, "CON-DOC-001", "동시성 시험", dept="FIN", level="C", allowed=["ALL_EMP"],
                                  review_needed=True, review_reason="low_confidence")
                v_con = await _insert_ver(owner, "CON-DOC-001", "v1.0", "pending_review",
                                          head=_header("CON-DOC-001", dept="FIN", review_reason="low_confidence"))

                app = _make_app(app_pool)
                async with http(app) as client:
                    # 22차 1-1 ①: 실제 DB 감사 INSERT 권한 오류 → 500 INTERNAL_ERROR + 변경 롤백
                    await owner.execute("REVOKE INSERT (action) ON auth_audit_log FROM rag_app")
                    try:
                        r500 = await client.put(f"{DOCS}/ERR-DOC-001/discoverable", json={"is_discoverable": True}, headers=_as("admin"))
                        assert r500.status_code == 500 and r500.json()["error"]["code"] == "INTERNAL_ERROR"
                        assert await owner.fetchval("SELECT is_discoverable FROM document WHERE doc_id = 'ERR-DOC-001'") is False

                        # 22차 1-1 ③: 변경점(3.3) doc_view 쓰기 실패해도 200 유지 + 운영 로그 기록
                        with caplog.at_level(logging.ERROR, logger="rag_shared.audit"):
                            r200 = await client.get(f"{DOCS}/ERR-GRA-001/versions/{v_gra}/diff", headers=_as("company_admin"))
                            assert r200.status_code == 200
                            await later.drain()
                        assert any(rec.event == "audit.write_failed" and rec.trace_id == r200.json()["trace_id"]
                                   for rec in caplog.records if hasattr(rec, "event"))
                    finally:
                        await owner.execute("GRANT INSERT (action) ON auth_audit_log TO rag_app")

                    # 22차 1-1 ②: 감사 쓰기 중 DB 연결 장애 → 503 SERVICE_UNAVAILABLE + 변경 롤백
                    real_record = audit.record
                    monkeypatch.setattr(doc_admin.audit, "record", AsyncMock(side_effect=asyncpg.PostgresConnectionError("lost")))
                    try:
                        r503 = await client.put(f"{DOCS}/ERR-DOC-001/discoverable", json={"is_discoverable": True}, headers=_as("admin"))
                        assert r503.status_code == 503 and r503.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
                        assert await owner.fetchval("SELECT is_discoverable FROM document WHERE doc_id = 'ERR-DOC-001'") is False
                    finally:
                        monkeypatch.setattr(doc_admin.audit, "record", real_record)

                    # 동시성: 선행 트랜잭션이 document FOR UPDATE 를 쥔 채 판을 rejected 로 바꾸는 동안
                    # 요청이 실제로 pg_locks 에서 대기한 뒤 잠금 해제 후 재조회해 409 REVIEW_VERSION_CHANGED 를 내는지 확인
                    blocker = await asyncpg.connect(db.dsn("postgres"))
                    try:
                        async with blocker.transaction():
                            await blocker.fetchrow("SELECT doc_id FROM document WHERE doc_id = 'CON-DOC-001' FOR UPDATE")
                            await blocker.execute(
                                "UPDATE document_version SET version_status = 'rejected' WHERE version_id = $1",
                                v_con,
                            )
                            task = asyncio.create_task(
                                client.post(f"{DOCS}/CON-DOC-001/versions/{v_con}/reject",
                                            json={"reason": "늦게 도착"}, headers=_as("fin"))
                            )
                            waited = False
                            for _ in range(50):
                                if await owner.fetchval(
                                    "SELECT EXISTS ("
                                    " SELECT 1 FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
                                    " WHERE a.datname = current_database() AND a.usename = 'rag_app' AND NOT l.granted"
                                    ")"
                                ):
                                    waited = True
                                    break
                                await asyncio.sleep(0.02)
                            assert waited, "요청이 document FOR UPDATE 잠금을 실제로 기다리지 않았습니다"
                        loser = await task
                    finally:
                        await blocker.close()
                    assert loser.status_code == 409
                    assert loser.json()["error"]["code"] == "REVIEW_VERSION_CHANGED"
                    assert loser.json()["error"]["detail"] == {"version_status": "rejected"}
                    assert await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'doc_reject' AND detail_json->>'doc_id' = 'CON-DOC-001'"
                    ) == 0

    asyncio.run(run())


# --- 4. 검수 화면 권한: 문서 열람 값 + 검수 대기 판 머리말 열람 값(인프라 리뷰 반영) ----------------------------


def test_review_access_uses_pending_header_as_real_rag_app():
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)
            now = datetime.now(KST)

            async with role_pool(db, "rag_app") as app_pool:
                pend = {}
                # 1 · 2: 문서는 일반 등급, 대기 판은 다른 부서(HR) A급
                # 3: 문서는 자기 부서(FIN) A급, 대기 판은 HR A급
                # 4: 대기 판 머리말에 등급 없음 → 문서 등급(C)으로 판정, 열람 부서는 그 판의 것(HR)이라 재무팀은 막힘
                # 5: 대기 판 머리말을 읽을 수 없음(없음)
                cases = {
                    "RVA-GEN-001": ("C", ["ALL_EMP"], _header("RVA-GEN-001", allowed=["HR"], level="A")),
                    "RVA-OWNA-001": ("A", ["FIN"], _header("RVA-OWNA-001", allowed=["HR"], level="A")),
                    "RVA-NOLV-001": ("C", ["ALL_EMP"], "---\ndoc_id: RVA-NOLV-001\ndept_owner: FIN\nallowed_depts: [HR]\n---\n"),
                    "RVA-UNR-001": ("C", ["ALL_EMP"], ""),
                }
                for did, (lvl, alw, head) in cases.items():
                    await _insert_doc(owner, did, f"검수 권한 {did}", dept="FIN", level=lvl, allowed=alw,
                                      review_needed=True, review_reason="low_confidence")
                    await _insert_ver(owner, did, "v1.0", "active", head=_header(did, level=lvl, allowed=alw),
                                      body="# 규정\n기존\n", created_at=now - timedelta(days=3), current=True)
                    pend[did] = await _insert_ver(owner, did, "v1.1", "pending_review", head=head, body="# 규정\n기밀 개정\n",
                                                  created_at=now - timedelta(hours=1))

                async def audits(action, did):
                    await later.drain()
                    rows = await owner.fetch(
                        "SELECT detail_json::text AS d FROM auth_audit_log WHERE action = $1 AND detail_json->>'doc_id' = $2",
                        action, did,
                    )
                    return [json.loads(r["d"]) for r in rows]

                def diff(did):
                    return f"{DOCS}/{did}/versions/{pend[did]}/diff"

                app = _make_app(app_pool)
                async with http(app) as client:
                    # 1. 부서 관리자: 변경점 404 + acl_denied(grade_a_denied, review), 반려도 404 이고 아무것도 안 바뀜
                    assert (await client.get(diff("RVA-GEN-001"), headers=_as("fin"))).status_code == 404
                    denied = await audits("acl_denied", "RVA-GEN-001")
                    assert [(a["via"], a["reason"]) for a in denied] == [("review", "grade_a_denied")]
                    r_rej = await client.post(f"{DOCS}/RVA-GEN-001/versions/{pend['RVA-GEN-001']}/reject",
                                              json={"reason": "반려"}, headers=_as("fin"))
                    assert r_rej.status_code == 404
                    assert await owner.fetchval("SELECT version_status FROM document_version WHERE version_id = $1",
                                                pend["RVA-GEN-001"]) == "pending_review"
                    assert await owner.fetchval("SELECT status FROM review_task WHERE target_id = $1",
                                                str(pend["RVA-GEN-001"])) == "pending"
                    assert tuple(await owner.fetchrow(
                        "SELECT is_admin_review_needed, review_reason FROM document WHERE doc_id = 'RVA-GEN-001'"
                    )) == (True, "low_confidence")
                    assert await audits("doc_reject", "RVA-GEN-001") == []

                    # 2. ADMIN(review_a 없음): 404, COMPANY_ADMIN: 변경점 200 + doc_view 1건(대기 판 version_id)
                    assert (await client.get(diff("RVA-GEN-001"), headers=_as("admin"))).status_code == 404
                    assert (await client.get(diff("RVA-GEN-001"), headers=_as("company_admin"))).status_code == 200
                    views = await audits("doc_view", "RVA-GEN-001")
                    assert [(v["version_id"], v["via"], v["security_level"], v["other_dept"]) for v in views] == [
                        (str(pend["RVA-GEN-001"]), "review_diff", "A", True)
                    ]

                    # 3. 문서는 자기 부서 A급이어도 대기 판이 다른 부서 A급이면 부서 관리자 404
                    assert (await client.get(diff("RVA-OWNA-001"), headers=_as("fin"))).status_code == 404

                    # 4. 대기 판의 열람 부서에 없으면 A급이 아니어도 404, ADMIN(COMMON)도 404, COMPANY_ADMIN 은 200
                    assert (await client.get(diff("RVA-NOLV-001"), headers=_as("fin"))).status_code == 404
                    assert [a["reason"] for a in await audits("acl_denied", "RVA-NOLV-001")] == ["dept_forbidden"]
                    assert (await client.get(diff("RVA-NOLV-001"), headers=_as("admin"))).status_code == 404
                    assert (await client.get(diff("RVA-NOLV-001"), headers=_as("company_admin"))).status_code == 200

                    # 5. 머리말을 읽을 수 없는 대기 판: 부서 관리자 · ADMIN 404(header_unreadable), COMPANY_ADMIN 200 + doc_view
                    assert (await client.get(diff("RVA-UNR-001"), headers=_as("fin"))).status_code == 404
                    assert [a["reason"] for a in await audits("acl_denied", "RVA-UNR-001")] == ["header_unreadable"]
                    assert (await client.get(diff("RVA-UNR-001"), headers=_as("admin"))).status_code == 404
                    assert (await client.get(diff("RVA-UNR-001"), headers=_as("company_admin"))).status_code == 200
                    assert [v["security_level"] for v in await audits("doc_view", "RVA-UNR-001")] == ["A"]

    asyncio.run(run())


def test_review_list_and_buttons_follow_pending_header_access_as_real_rag_app():
    """대기 판이 검수 화면 권한에 막히면 검수 목록(view=review)에서 빠지고, 다른 view · 상세에서는 승인 · 반려 버튼이 false."""

    from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old

    designated_uid = uuid.UUID(int=2097)

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)
            raw_policy = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
            raw_policy["review"]["designated_reviewers"] = [{
                "user_id": str(designated_uid), "dept_codes": ["FIN"], "doc_types": ["official_policy"],
                "can_approve": True, "can_reject": True,
            }]
            policy = read_old(raw_policy)

            async with role_pool(db, "rag_app") as app_pool:
                pend = {}
                for did, head in (("RVL-BLK-001", _header("RVL-BLK-001", allowed=["HR"], level="A")),
                                  ("RVL-OK-001", _header("RVL-OK-001"))):
                    await _insert_doc(owner, did, f"검수 목록 {did}", dept="FIN", level="C", allowed=["ALL_EMP"],
                                      review_needed=True, review_reason="low_confidence")
                    pend[did] = await _insert_ver(owner, did, "v1.0", "pending_review", head=head)

                app = _make_app(app_pool)
                app.state.upload_review_policy = policy
                contexts = {
                    "company_admin": _ctx(ADMIN_UID, "COMPANY_ADMIN", "COMMON"),
                    "admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"),
                    "fin": _ctx(FIN, "DEPT_MANAGER", "FIN"),
                    "designated": _ctx(designated_uid, "EMPLOYEE", "FIN"),
                }

                async def auth(request: Request):
                    return contexts[request.headers["x-actor"]]

                app.dependency_overrides[get_auth_context] = auth

                def buttons(docs):
                    return {d["doc_id"]: (d["pending"]["can_approve"], d["pending"]["can_reject"])
                            for d in docs if d["doc_id"].startswith("RVL-")}

                async with http(app) as client:
                    # 부서 관리자 · 지정 검수자: 검수 목록에서 막힌 대기 판 문서는 빠짐
                    for actor in ("fin", "designated"):
                        rev = await client.get(DOCS, params={"view": "review"}, headers=_as(actor))
                        assert rev.status_code == 200, actor
                        assert buttons(rev.json()["documents"]) == {"RVL-OK-001": (True, True)}, actor
                        # 상세는 열리되(본문 없음) 버튼은 false, 변경점 · 승인은 404
                        det = await client.get(f"{DOCS}/RVL-BLK-001", headers=_as(actor))
                        assert det.status_code == 200, actor
                        assert (det.json()["pending"]["can_approve"], det.json()["pending"]["can_reject"]) == (False, False)
                        assert (await client.get(f"{DOCS}/RVL-BLK-001/versions/{pend['RVL-BLK-001']}/diff",
                                                 headers=_as(actor))).status_code == 404, actor
                    # 다른 view: 부서 관리자에게 문서는 보이고 버튼만 false
                    all_docs = await client.get(DOCS, headers=_as("fin"))
                    assert buttons(all_docs.json()["documents"]) == {"RVL-BLK-001": (False, False), "RVL-OK-001": (True, True)}
                    # ADMIN(review_a 없음): RVL-BLK 빠짐. COMPANY_ADMIN: 둘 다 검수 목록에 있음
                    rev_admin = await client.get(DOCS, params={"view": "review"}, headers=_as("admin"))
                    assert buttons(rev_admin.json()["documents"]) == {"RVL-OK-001": (True, True)}
                    rev_chief = await client.get(DOCS, params={"view": "review"}, headers=_as("company_admin"))
                    assert buttons(rev_chief.json()["documents"]) == {"RVL-BLK-001": (False, True), "RVL-OK-001": (True, True)}

    asyncio.run(run())


def test_rejection_reason_follows_version_header_visibility():
    """검토 5 P1: FIN 전용 대기 판을 반려한 뒤 문서 열람 부서를 HR 로 바꿔도 판 머리말이 FIN 에 남으면 HR ADMIN 에게
    versions[].rejection.reason 과 view=draft 의 last_rejection.reason 이 노출되지 않고, 초안 최신 반려는 열 수 있는 판 가운데서 고름."""
    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await apply_increment(owner, "20261209_01_review_task_update_grant")
            await _seed_users(owner)
            await _insert_doc(owner, "ADM-REJ-MOVED", "반려 후 이동", dept="FIN", level="B", allowed=["FIN"],
                              review_needed=True, review_reason="low_confidence")
            v_fin = await _insert_ver(owner, "ADM-REJ-MOVED", "v1.0", "pending_review",
                                      head=_header("ADM-REJ-MOVED", level="B", allowed=["FIN"]))
            await _insert_doc(owner, "ADM-REJ-MIXED", "혼합 반려 초안", dept="HR", level="B", allowed=["HR"])
            v_hr = await _insert_ver(owner, "ADM-REJ-MIXED", "v1.0", "rejected",
                                     head=_header("ADM-REJ-MIXED", level="B", allowed=["HR"]))
            v_fin2 = await _insert_ver(owner, "ADM-REJ-MIXED", "v1.1", "rejected",
                                       head=_header("ADM-REJ-MIXED", level="B", allowed=["FIN"]))
            t1 = datetime.now(UTC) - timedelta(hours=2)
            t2 = datetime.now(UTC) - timedelta(hours=1)
            await owner.execute(
                "INSERT INTO auth_audit_log (action, actor_user_id, detail_json, created_at) VALUES"
                " ('doc_reject', $1, $2::jsonb, $3), ('doc_reject', $1, $4::jsonb, $5)",
                ADMIN_UID,
                json.dumps({"doc_id": "ADM-REJ-MIXED", "version_id": str(v_hr), "reason": "인사 판 반려 사유"}, ensure_ascii=False),
                t1,
                json.dumps({"doc_id": "ADM-REJ-MIXED", "version_id": str(v_fin2), "reason": "재무 기밀 사유"}, ensure_ascii=False),
                t2,
            )

            async with role_pool(db, "rag_app") as app_pool, http(_make_app(app_pool)) as client:
                # 1) 전사 관리자가 FIN 전용 대기 판을 자유 입력 사유로 반려 → 문서 열람 부서를 HR 로 변경
                rej = await client.post(f"{DOCS}/ADM-REJ-MOVED/versions/{v_fin}/reject",
                                        json={"reason": "재무 본문 발췌 반려"}, headers=_as("company_admin"))
                assert rej.status_code == 200, rej.text
                acl = await client.patch(f"{DOCS}/ADM-REJ-MOVED/acl",
                                         json={"security_level": "B", "allowed_depts": ["HR"], "reason": "부서 이관"},
                                         headers=_as("company_admin"))
                assert acl.status_code == 200, acl.text

                # 2) HR ADMIN: 상세 · 초안 목록 어디에도 FIN 판의 반려 사유 없음. 혼합 초안은 열 수 있는 v1.0 의 사유를 고름
                drf_hr = await client.get(DOCS, params={"view": "draft"}, headers=_as("admin_hr"))
                assert drf_hr.status_code == 200, drf_hr.text
                assert "재무 본문 발췌 반려" not in drf_hr.text and "재무 기밀 사유" not in drf_hr.text
                by_id_hr = {d["doc_id"]: d["last_rejection"] for d in drf_hr.json()["documents"]}
                assert by_id_hr["ADM-REJ-MOVED"] is None
                assert by_id_hr["ADM-REJ-MIXED"]["reason"] == "인사 판 반려 사유"

                det_moved_hr = await client.get(f"{DOCS}/ADM-REJ-MOVED", headers=_as("admin_hr"))
                assert det_moved_hr.status_code == 200 and "재무 본문 발췌 반려" not in det_moved_hr.text
                assert det_moved_hr.json()["versions"][0]["rejection"] is None

                det_mixed_hr = await client.get(f"{DOCS}/ADM-REJ-MIXED", headers=_as("admin_hr"))
                vmap_hr = {v["doc_version"]: v["rejection"] for v in det_mixed_hr.json()["versions"]}
                assert vmap_hr["v1.1"] is None and vmap_hr["v1.0"]["reason"] == "인사 판 반려 사유"

                # 3) 전사 관리자: 두 문서의 FIN 판 반려 사유가 모두 보임
                drf_chief = await client.get(DOCS, params={"view": "draft"}, headers=_as("company_admin"))
                by_id_chief = {d["doc_id"]: d["last_rejection"] for d in drf_chief.json()["documents"]}
                assert by_id_chief["ADM-REJ-MOVED"]["reason"] == "재무 본문 발췌 반려"
                assert by_id_chief["ADM-REJ-MIXED"]["reason"] == "재무 기밀 사유"
                det_moved_chief = await client.get(f"{DOCS}/ADM-REJ-MOVED", headers=_as("company_admin"))
                assert det_moved_chief.json()["versions"][0]["rejection"]["reason"] == "재무 본문 발췌 반려"

    asyncio.run(run())


def test_approve_self_opening_is_blocked_and_audited():
    """검토 5 P2: review_a 와 OJT 보기만 받은 HR 시스템 관리자가 B/HR 사규를 OJT 로 바꾸는 대기 판을 승인하면
    403 + acl_denied(via=review, reason=role_required), 상세의 can_approve=False, 전사 관리자는 202."""
    from fakes import settings_snapshot
    from rag_shared.policy_settings import parse_setting

    async def run():
        async with isolated_db() as db:
            owner = db.owner
            await _seed_users(owner)
            await _insert_doc(owner, "ADM-APR-OJT", "사규에서 OJT", dept="HR", level="B", allowed=["HR"],
                              doc_type="official_policy", review_needed=True, review_reason="manual_review")
            v_ojt = await _insert_ver(owner, "ADM-APR-OJT", "v1.0", "pending_review",
                                      head=_header("ADM-APR-OJT", dept="HR", level="B", allowed=["HR"], doc_type="ojt_guide"))

            async with role_pool(db, "rag_app") as app_pool:
                app = _make_app(app_pool)
                roles_raw = parse_setting("roles", {
                    "roles": {
                        "EMPLOYEE": {"name": "사원"}, "NEW_HIRE": {"name": "신입사원"},
                        "DEPT_MANAGER": {"name": "부서 관리자"},
                        "ADMIN": {"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["review_a"]},
                        "COMPANY_ADMIN": {"name": "전사 관리자"},
                    },
                })
                views_raw = parse_setting("document_view_permissions", {
                    "rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": ["own_dept"], "doc_types": ["ojt_guide"]}],
                    "hide_answers_citing_levels": [],
                })
                app.state.settings_snapshot = settings_snapshot(roles=roles_raw, document_view_permissions=views_raw)
                async with http(app) as client:
                    det = await client.get(f"{DOCS}/ADM-APR-OJT", headers=_as("admin_hr"))
                    assert det.status_code == 200
                    assert det.json()["pending"]["can_approve"] is False
                    assert det.json()["pending"]["can_reject"] is True

                    before = await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ADM-APR-OJT'"
                    )
                    res = await client.post(f"{DOCS}/ADM-APR-OJT/versions/{v_ojt}/approve", json={}, headers=_as("admin_hr"))
                    assert res.status_code == 403, res.text
                    await later.drain()
                    rows = await owner.fetch(
                        "SELECT detail_json::text AS d FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ADM-APR-OJT'"
                    )
                    assert len(rows) == before + 1
                    d = json.loads(rows[-1]["d"])
                    assert (d["via"], d["reason"]) == ("review", "role_required")

                    ok = await client.post(f"{DOCS}/ADM-APR-OJT/versions/{v_ojt}/approve", json={}, headers=_as("company_admin"))
                    assert ok.status_code == 202, ok.text

                    # 검토 6 P2: B/HR 대기 판의 문서를 A/HR 로 좁힌 뒤 grade_a 없는 review_a HR 관리자가 승인 → 게시 뒤 A/HR 유지이므로 202, acl_denied 0건
                    await _insert_doc(owner, "ADM-APR-NARROW", "A급으로 좁힌 문서", dept="HR", level="A", allowed=["HR"],
                                      doc_type="official_policy", review_needed=True, review_reason="manual_review")
                    v_b = await _insert_ver(owner, "ADM-APR-NARROW", "v1.0", "pending_review",
                                            head=_header("ADM-APR-NARROW", dept="HR", level="B", allowed=["HR"], doc_type="official_policy"))
                    roles_no_a = parse_setting("roles", {
                        "roles": {
                            "EMPLOYEE": {"name": "사원"}, "NEW_HIRE": {"name": "신입사원"},
                            "DEPT_MANAGER": {"name": "부서 관리자"},
                            "ADMIN": {"name": "시스템 관리자", "can": ["review_a"]},
                            "COMPANY_ADMIN": {"name": "전사 관리자"},
                        },
                    })
                    app.state.settings_snapshot = settings_snapshot(roles=roles_no_a)
                    det2 = await client.get(f"{DOCS}/ADM-APR-NARROW", headers=_as("admin_hr"))
                    assert det2.status_code == 200 and det2.json()["pending"]["can_approve"] is True
                    before2 = await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ADM-APR-NARROW'"
                    )
                    res2 = await client.post(f"{DOCS}/ADM-APR-NARROW/versions/{v_b}/approve", json={}, headers=_as("admin_hr"))
                    assert res2.status_code == 202, res2.text
                    await later.drain()
                    assert await owner.fetchval(
                        "SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'doc_id' = 'ADM-APR-NARROW'"
                    ) == before2

    asyncio.run(run())
