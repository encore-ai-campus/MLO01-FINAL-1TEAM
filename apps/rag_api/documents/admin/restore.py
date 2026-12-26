"""문서 관리 파이프라인 복원 작업 4종(4.1 승인 · 6.1 되돌리기 · 6.2 되살리기 · 6.3 복원 결과)."""
import json
from collections.abc import Collection, Mapping
from datetime import date
from typing import Any
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import (
    OptionalReasonRequest,
    ReactivateVersionRequest,
    RestoreAccessChange,
    RestoreJobAcceptedResponse,
    RestoreJobStatusResponse,
    RollbackVersionRequest,
)
from rag_api.documents.admin.common import (
    ENQUEUE_RESTORE_JOB_SQL,
    EXISTING_RESTORE_JOB_SQL,
    GET_ACTIVE_RESTORE_JOB_SQL,
    GET_FINISHED_RESTORE_JOB_SQL,
    _conflict,
    _fetch_doc_and_versions,
    _find_current,
    _iso_date,
    _review_access,
    _review_version_changed,
    _to_kst,
    scope_predicate,
    valid_pending_doc_type,
)
from rag_api.documents.admin.restore_access import access_change, restored_access, version_blocks
from rag_api.documents.service import audit_later, denial_detail, not_found
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.current_version import today_kst
from rag_shared.policy import ACCESS_KEYS
from rag_shared.policy.protection import Gate, blocks
from rag_shared.source_check import approval_scope_fits
from rag_shared.sql import render
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import DocumentWorkflowPolicy, evaluate_review


def _restore_before_snapshot(doc: Mapping[str, Any], db_cur: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        "current_version_id": str(doc["current_version_id"]) if doc["current_version_id"] is not None else None,
        "current_effective_to": _iso_date(db_cur["effective_to"]) if db_cur is not None else None,
        "security_level": doc["security_level"],
        "allowed_depts": list(doc["allowed_depts"]),
        "is_discoverable": doc["is_discoverable"],
        "dept_owner": doc["dept_owner"],
    }


def _restore_accepted(job_id: UUID, warnings: list[str], trace_id: str, change: RestoreAccessChange | None = None) -> RestoreJobAcceptedResponse:
    return RestoreJobAcceptedResponse(
        job_id=job_id,
        status_url=f"/admin/v1/documents/restore-jobs/{job_id}",
        access_change=change,
        warnings=warnings,
        trace_id=trace_id,
    )


async def _enqueue_restore_job(
    conn,
    kind: str,
    doc: Mapping[str, Any],
    base_cur: Mapping[str, Any] | None,
    target: Mapping[str, Any],
    ctx: AuthContext,
    masked_reason: str | None,
    trace_id: str,
    ip: str | None,
    *,
    extra: dict[str, Any] | None = None,
) -> UUID:
    """복원 작업 적재 + 신규 적재 시에만 같은 트랜잭션에 감사 기록. 같은 문서 · 대상 판의 끝나지 않은 작업이 있으면
    요청 내용(종류 · 요청 때 스냅샷 · 바뀔 열람 값 · 되살리기 종료일)이 그 작업의 요청 감사와 같을 때만 기존 job_id(감사 0건),
    다르거나 요청 감사를 못 찾으면 409 RESTORE_IN_PROGRESS(detail.job_id). 사유 · 요청자는 견주지 않음."""
    doc_id = doc["doc_id"]
    snapshot = _restore_before_snapshot(doc, base_cur)
    extra = dict(extra or {})
    after = extra.pop("after", None)
    # 열람 값 칸에는 바뀔 값, `before` 에는 요청 때 값. `before` 를 모르는 옛 워커는 열람 값 칸을 문서와 견주므로 좁아지는 작업을 스스로 건너뜀
    access = {**after, "before": {key: snapshot[key] for key in ACCESS_KEYS}} if after else {}
    payload: dict[str, Any] = {
        "kind": kind, "doc_id": doc_id, "version_id": str(target["version_id"]),
        **snapshot, **access, **extra, "requested_by": str(ctx.user_id) if ctx.user_id is not None else None,
    }
    audit_detail: dict[str, Any] = {
        "doc_id": doc_id, "version_id": str(target["version_id"]), "doc_version": target["doc_version"],
        "deferred": True, "before": snapshot, "after": after, **extra, "trace_id": trace_id,
    }
    if masked_reason is not None:
        audit_detail["reason"] = masked_reason
    encoded = json.dumps(payload, ensure_ascii=False)
    for _ in range(2):
        job_id = await conn.fetchval(ENQUEUE_RESTORE_JOB_SQL, doc_id, target["version_id"], encoded, trace_id)
        if job_id is not None:
            await audit.record(conn, f"doc_{kind}", ctx.user_id, None, {**audit_detail, "job_id": str(job_id)}, ip)
            return job_id
        existing = await conn.fetchval(EXISTING_RESTORE_JOB_SQL, doc_id, target["version_id"])
        if existing is not None:
            prior = await audit.get_restore_request_audit(conn, existing)
            asked = (kind, snapshot, after, extra.get("effective_to"))
            if prior is None or (prior["kind"], prior["before"], prior["after"], prior["effective_to"]) != asked:
                raise _conflict("RESTORE_IN_PROGRESS", "내용이 다른 복원 작업이 진행 중입니다.", job_id=str(existing))
            return existing
    raise _conflict("RESTORE_RACE", "진행 중인 복원 작업 상태를 확인하지 못했습니다.")


async def approve_version(
    pool,
    doc_id: str,
    version_id: UUID,
    body: OptionalReasonRequest,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None,
    policy: DocumentWorkflowPolicy,
    pii_block: Collection[str],
) -> RestoreJobAcceptedResponse:
    """4.1 검수 대기 판 승인(202). DB 원본 current_version_id · 소관 부서 · 열람 값을 작업에 담아 넘김."""
    masked_reason, warnings = check_reason(body.reason, pii_block)

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(
            conn, ctx, doc_id, lock=True, policy=policy, include_designated=True,
            require_pending_for_designated=True, exclude_outside_grade_a=False,
        )
        target = next((v for v in versions if v["version_id"] == version_id), None)
        if target is None:
            raise not_found()

        access = _review_access(ctx, doc, target)
        if access.blocked:
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "review", access.reason, trace_id), ip)
            raise not_found()

        if target["version_status"] != "pending_review":
            raise _review_version_changed(target["version_status"])

        target_meta = split_header(target["head"])[0]
        pending_doc_type = valid_pending_doc_type(target_meta)
        decision = evaluate_review(
            policy,
            ctx,
            doc_dept_owner=doc["dept_owner"],
            doc_type=doc["doc_type"],
            pending_doc_type=pending_doc_type,
            uploaded_by=target["uploaded_by"],
            action="approve",
        )
        if not decision.allowed:
            raise ApiError(403, decision.error_code, decision.message)
        if not approval_scope_fits(doc, target_meta):
            raise _conflict("APPROVAL_ACL_CONFLICT", "게시 전에 문서와 검수 대기 판의 열람 범위를 확인해 주세요.")

        db_cur = next((v for v in versions if v["version_id"] == doc["current_version_id"]), None)
        job_id = await _enqueue_restore_job(conn, "approve", doc, db_cur, target, ctx, masked_reason, trace_id, ip)

    return _restore_accepted(job_id, warnings, trace_id)


async def rollback_version(
    pool,
    doc_id: str,
    body: RollbackVersionRequest,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy,
    pii_block: Collection[str],
) -> RestoreJobAcceptedResponse:
    """6.1 직전 보관 판(N-1)으로 되돌리기(ADMIN 전용, 202). 소속 밖 A급은 404 + acl_denied(via=rollback)."""
    masked_reason, warnings = check_reason(body.reason, pii_block)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True, policy=policy)
        if blocks(Gate.HANDLE, ctx, doc):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "rollback", "grade_a_denied", trace_id), ip)
            raise not_found()

        cur = _find_current(doc, versions, day)
        if cur is None or cur["version_id"] != body.current_version_id:
            raise _conflict("CURRENT_CHANGED", "현행 판이 화면에서 보던 판과 다릅니다.")

        previous = next(
            (v for v in versions if v["version_status"] == "archived" and v["version_key"] < cur["version_key"]),
            None,
        )
        if previous is None:
            raise _conflict("NO_PREVIOUS", "되돌릴 이전 보관 판이 없습니다.")
        if previous["pii_purged_at"] is not None:
            raise _conflict("PII_PURGED", "퇴사자 폐기로 치환된 판은 되돌릴 수 없습니다.")

        if version_blocks(ctx, doc, previous):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "rollback", "grade_a_denied", trace_id), ip)
            raise not_found()
        after = await restored_access(conn, doc, previous)
        job_id = await _enqueue_restore_job(conn, "rollback", doc, cur, previous, ctx, masked_reason, trace_id, ip, extra={"after": after})

    return _restore_accepted(job_id, warnings, trace_id, access_change(doc, after))


async def reactivate_version(
    pool,
    doc_id: str,
    body: ReactivateVersionRequest,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy,
    pii_block: Collection[str],
) -> RestoreJobAcceptedResponse:
    """6.2 보관 판 되살리기(ADMIN 전용, 202). 소속 밖 A급은 404 + acl_denied(via=reactivate)."""
    day = today or today_kst()
    if body.effective_to is not None and body.effective_to < day:
        raise ApiError(422, "VALIDATION_FAILED", "effective_to: 오늘 이후 날짜여야 합니다.", {"field": "effective_to"})
    masked_reason, warnings = check_reason(body.reason, pii_block)

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True, policy=policy)
        if blocks(Gate.HANDLE, ctx, doc):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "reactivate", "grade_a_denied", trace_id), ip)
            raise not_found()

        target = next((v for v in versions if v["version_id"] == body.version_id), None)
        if target is None:
            raise not_found()

        if any(v["version_status"] == "active" for v in versions):
            raise _conflict("HAS_ACTIVE", "활성 판이 있는 문서는 되살릴 수 없습니다.")
        if target["version_status"] != "archived":
            raise _conflict("NOT_ARCHIVED", "보관(archived) 상태의 판만 되살릴 수 있습니다.")
        if target["pii_purged_at"] is not None:
            raise _conflict("PII_PURGED", "퇴사자 폐기로 치환된 판은 되살릴 수 없습니다.")

        if version_blocks(ctx, doc, target):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "reactivate", "grade_a_denied", trace_id), ip)
            raise not_found()
        after = await restored_access(conn, doc, target)
        db_cur = next((v for v in versions if v["version_id"] == doc["current_version_id"]), None)
        job_id = await _enqueue_restore_job(
            conn, "reactivate", doc, db_cur, target, ctx, masked_reason, trace_id, ip,
            extra={"after": after, "effective_to": _iso_date(body.effective_to)},
        )

    return _restore_accepted(job_id, warnings, trace_id, access_change(doc, after))


async def get_restore_job(
    pool,
    job_id: UUID,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None = None,
    policy: DocumentWorkflowPolicy,
) -> RestoreJobStatusResponse:
    """6.3 복원 작업 결과 조회. 작업 표 → 결과 표 순으로 읽고, 종류 · 대상 판 · 요청 시각은 감사에서 읽음."""
    scope = scope_predicate(
        ctx,
        policy=policy,
        include_designated=True,
        require_pending_for_designated=False,
        exclude_outside_grade_a=False,
    )
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        a_sql, a_args = render(GET_ACTIVE_RESTORE_JOB_SQL, scope=scope, job_id=job_id)
        active = await conn.fetchrow(a_sql, *a_args)
        finished = None
        if active is None:
            f_sql, f_args = render(GET_FINISHED_RESTORE_JOB_SQL, scope=scope, job_id=job_id)
            finished = await conn.fetchrow(f_sql, *f_args)
            if finished is None:
                raise not_found()
        row = active if active is not None else finished
        is_own_dept_manager = ctx.role == "DEPT_MANAGER" and row["dept_owner"] == ctx.dept_code
        if blocks(Gate.RECORD, ctx, row):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, row["doc_id"], "review", "grade_a_denied", trace_id), ip)
            raise not_found()
        req_audit = await audit.get_restore_request_audit(conn, job_id)

    job_kind = req_audit["kind"] if req_audit is not None else None
    if ctx.role != "ADMIN" and not is_own_dept_manager:
        if job_kind != "approve":
            raise not_found()
        can_approve = evaluate_review(
            policy,
            ctx,
            doc_dept_owner=row["dept_owner"],
            doc_type=row["doc_type"],
            uploaded_by=None,
            action="approve",
        ).allowed
        if not can_approve:
            raise not_found()

    if active is not None:
        doc_id = active["doc_id"]
        state = "processing" if active["job_status"] == "processing" else "queued"
        result_code = None
        target_version_id = active["target_version_id"]
        requested_at = _to_kst(req_audit["requested_at"] if req_audit is not None else active["created_at"])
        finished_at = None
    else:
        doc_id = finished["doc_id"]
        outcome = finished["outcome"]
        state = outcome if outcome in ("done", "skipped", "failed") else "failed"
        result_code = finished["result_code"]
        target_version_id = (
            req_audit["target_version_id"]
            if req_audit is not None and req_audit["target_version_id"] is not None
            else finished["version_id"]
        )
        requested_at = _to_kst(req_audit["requested_at"]) if req_audit is not None else None
        finished_at = _to_kst(finished["finished_at"])

    return RestoreJobStatusResponse(
        job_id=job_id,
        doc_id=doc_id,
        kind=req_audit["kind"] if req_audit is not None else None,
        target_version_id=target_version_id,
        state=state,
        result_code=result_code,
        requested_at=requested_at,
        finished_at=finished_at,
        access_change=access_change(req_audit["before"], req_audit["after"]) if req_audit is not None else None,
        trace_id=trace_id,
    )
