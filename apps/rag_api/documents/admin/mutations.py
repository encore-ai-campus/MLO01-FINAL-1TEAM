"""문서 관리 동기 상태 변경 6종(반려 · 버림 · 급히 내리기 · 연장 · 종료 · 담당자 확인, documents_admin.md §4~§5)."""
from collections.abc import Collection
from datetime import date
from typing import Any
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import (
    AdminDocumentResponse,
    ExtendRequest,
    OptionalReasonRequest,
    RejectVersionRequest,
    UnpublishRequest,
)
from rag_api.documents.admin.common import (
    _conflict,
    _fetch_doc_and_versions,
    _find_current,
    _find_pending,
    _has_pending_quarterly_task,
    _iso_date,
    _iso_kst,
    _pending_reason_from_header,
    _review_access,
    _review_version_changed,
    build_document,
    valid_pending_doc_type,
)
from rag_api.documents.service import audit_later, denial_detail, not_found
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.current_version import today_kst
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import DocumentWorkflowPolicy, evaluate_review


async def reject_version(
    pool,
    doc_id: str,
    version_id: UUID,
    body: RejectVersionRequest,
    ctx: AuthContext,
    cycle: DocumentReviewCycle,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy,
    pii_block: Collection[str],
) -> AdminDocumentResponse:
    """4.2 검수 대기 판 반려."""
    masked_reason, warnings = check_reason(body.reason, pii_block)
    day = today or today_kst()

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
            action="reject",
        )
        if not decision.allowed:
            raise ApiError(403, decision.error_code, decision.message)

        await conn.execute(
            "UPDATE document_version SET version_status = 'rejected' WHERE version_id = $1 AND doc_id = $2",
            version_id,
            doc_id,
        )
        await conn.execute(
            "UPDATE review_task SET status = 'rejected', decided_by = $2, decision_note = $3, decided_at = NOW()"
            " WHERE task_type = 'doc_classify' AND status = 'pending'"
            "   AND ((target_type = 'document_version' AND target_id = $1)"
            "        OR (target_type = 'document' AND target_id = $4))",
            str(version_id),
            ctx.user_id,
            masked_reason,
            doc_id,
        )

        other_pending = next((v for v in versions if v["version_id"] != version_id and v["version_status"] == "pending_review"), None)
        if other_pending is not None:
            new_reason = _pending_reason_from_header(other_pending, doc["review_reason"])
        elif await _has_pending_quarterly_task(conn, doc_id) or (
            doc["is_admin_review_needed"] and doc["review_reason"] == "quarterly_overdue"
        ):
            new_reason = "quarterly_overdue"
        else:
            new_reason = None

        await conn.execute(
            "UPDATE document SET is_admin_review_needed = $2, review_reason = $3 WHERE doc_id = $1",
            doc_id,
            new_reason is not None,
            new_reason,
        )
        await audit.record(
            conn,
            "doc_reject",
            ctx.user_id,
            None,
            {
                "doc_id": doc_id,
                "version_id": str(target["version_id"]),
                "doc_version": target["doc_version"],
                "content_hash": target["content_hash"],
                "before": {"version_status": "pending_review"},
                "after": {"version_status": "rejected"},
                "reason": masked_reason,
                "trace_id": trace_id,
            },
            ip,
        )
        updated_doc, updated_versions = await _fetch_doc_and_versions(
            conn, ctx, doc_id, policy=policy, include_designated=True, require_pending_for_designated=False
        )

    summary = build_document(updated_doc, updated_versions, day, cycle, ctx=ctx, policy=policy)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def abandon_document(
    pool,
    doc_id: str,
    body: OptionalReasonRequest,
    ctx: AuthContext,
    cycle: DocumentReviewCycle,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy,
    pii_block: Collection[str],
) -> AdminDocumentResponse:
    """4.3 반려된 새 문서(`state == 'draft'`) 버림. 이미 버린 문서 포함 그 밖은 409 NOT_DRAFT."""
    masked_reason, warnings = check_reason(body.reason, pii_block)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True, policy=policy)
        current_view = build_document(doc, versions, day, cycle, ctx=ctx, policy=policy)
        if current_view.state != "draft":
            raise _conflict("NOT_DRAFT", "다듬는 중(draft) 상태의 문서만 버릴 수 있습니다.")

        await conn.execute("UPDATE document SET is_abandoned = TRUE, abandoned_at = NOW() WHERE doc_id = $1", doc_id)
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "before": {"is_abandoned": False},
            "after": {"is_abandoned": True},
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        await audit.record(conn, "doc_abandon", ctx.user_id, None, detail, ip)
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id, policy=policy)

    summary = build_document(updated_doc, updated_versions, day, cycle, ctx=ctx, policy=policy)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def unpublish_document(
    pool,
    doc_id: str,
    body: UnpublishRequest,
    ctx: AuthContext,
    cycle: DocumentReviewCycle,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy,
    pii_block: Collection[str],
) -> AdminDocumentResponse:
    """5.1 급히 내리기. 현행 판을 archived · 종료일=오늘, 포인터 NULL(검수 대기 판·표시 유지)."""
    masked_reason, warnings = check_reason(body.reason, pii_block)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True, policy=policy)
        cur = _find_current(doc, versions, day)
        if cur is None:
            raise _conflict("NO_CURRENT", "내릴 현행 판이 없습니다.")

        await conn.execute(
            "UPDATE document_version SET version_status = 'archived', effective_to = $2 WHERE version_id = $1 AND doc_id = $3",
            cur["version_id"],
            day,
            doc_id,
        )
        await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", doc_id)
        await audit.record(
            conn,
            "doc_unpublish",
            ctx.user_id,
            None,
            {
                "doc_id": doc_id,
                "version_id": str(cur["version_id"]),
                "doc_version": cur["doc_version"],
                "before": {
                    "version_status": cur["version_status"],
                    "effective_to": _iso_date(cur["effective_to"]),
                    "current_version_id": str(cur["version_id"]),
                },
                "after": {
                    "version_status": "archived",
                    "effective_to": day.isoformat(),
                    "current_version_id": None,
                },
                "reason": masked_reason,
                "trace_id": trace_id,
            },
            ip,
        )
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id, policy=policy)

    summary = build_document(updated_doc, updated_versions, day, cycle, ctx=ctx, policy=policy)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def extend_document(
    pool,
    doc_id: str,
    body: ExtendRequest,
    ctx: AuthContext,
    cycle: DocumentReviewCycle,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy,
    pii_block: Collection[str],
) -> AdminDocumentResponse:
    """5.2 현행 판 효력 종료일 연장(또는 종료일 없음). 바뀐 값이 없으면 200 · 감사 0건."""
    day = today or today_kst()
    if body.effective_to is not None and body.effective_to < day:
        raise ApiError(422, "VALIDATION_FAILED", "effective_to: 오늘 이후 날짜여야 합니다.", {"field": "effective_to"})
    masked_reason, warnings = check_reason(body.reason, pii_block)

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True, policy=policy)
        cur = _find_current(doc, versions, day)
        if cur is None:
            raise _conflict("NO_CURRENT", "연장할 현행 판이 없습니다.")

        if cur["effective_to"] == body.effective_to:
            summary = build_document(doc, versions, day, cycle, ctx=ctx, policy=policy)
            return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)

        await conn.execute(
            "UPDATE document_version SET effective_to = $2 WHERE version_id = $1 AND doc_id = $3",
            cur["version_id"],
            body.effective_to,
            doc_id,
        )
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "version_id": str(cur["version_id"]),
            "doc_version": cur["doc_version"],
            "before": {"effective_to": _iso_date(cur["effective_to"])},
            "after": {"effective_to": _iso_date(body.effective_to)},
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        await audit.record(conn, "doc_extend", ctx.user_id, None, detail, ip)
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id, policy=policy)

    summary = build_document(updated_doc, updated_versions, day, cycle, ctx=ctx, policy=policy)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def expire_document(
    pool,
    doc_id: str,
    body: OptionalReasonRequest,
    ctx: AuthContext,
    cycle: DocumentReviewCycle,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy,
    pii_block: Collection[str],
) -> AdminDocumentResponse:
    """5.3 현행 판 수동 종료(`effective_to = today`). 이미 오늘이면 200 · 감사 0건."""
    masked_reason, warnings = check_reason(body.reason, pii_block)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True, policy=policy)
        cur = _find_current(doc, versions, day)
        if cur is None:
            raise _conflict("NO_CURRENT", "종료할 현행 판이 없습니다.")

        if cur["effective_to"] == day:
            summary = build_document(doc, versions, day, cycle, ctx=ctx, policy=policy)
            return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)

        await conn.execute(
            "UPDATE document_version SET effective_to = $2 WHERE version_id = $1 AND doc_id = $3",
            cur["version_id"],
            day,
            doc_id,
        )
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "version_id": str(cur["version_id"]),
            "doc_version": cur["doc_version"],
            "before": {"effective_to": _iso_date(cur["effective_to"])},
            "after": {"effective_to": day.isoformat()},
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        await audit.record(conn, "doc_expire", ctx.user_id, None, detail, ip)
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id, policy=policy)

    summary = build_document(updated_doc, updated_versions, day, cycle, ctx=ctx, policy=policy)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def verify_document(
    pool,
    doc_id: str,
    ctx: AuthContext,
    cycle: DocumentReviewCycle,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy,
) -> AdminDocumentResponse:
    """5.4 담당자 확인. `last_verified_at = NOW()` + 열린 `quarterly_overdue` 검토 작업 닫기 + 검수 표시 재계산."""
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True, policy=policy)
        cur = _find_current(doc, versions, day)
        if cur is None:
            raise _conflict("NO_CURRENT", "확인할 현행 판이 없습니다.")

        await conn.execute(
            "UPDATE review_task SET status = 'approved', decided_by = $2, decided_at = NOW()"
            " WHERE task_type = 'quarterly_overdue' AND target_type = 'document'"
            "   AND target_id = $1 AND status = 'pending'",
            doc_id,
            ctx.user_id,
        )

        pending_row = _find_pending(versions)
        new_reason = _pending_reason_from_header(pending_row, doc["review_reason"]) if pending_row is not None else None
        new_verified_at = await conn.fetchval(
            "UPDATE document SET last_verified_at = NOW(), is_admin_review_needed = $2, review_reason = $3"
            " WHERE doc_id = $1 RETURNING last_verified_at",
            doc_id,
            new_reason is not None,
            new_reason,
        )
        await audit.record(
            conn,
            "doc_verify",
            ctx.user_id,
            None,
            {
                "doc_id": doc_id,
                "version_id": str(cur["version_id"]),
                "doc_version": cur["doc_version"],
                "before": {"last_verified_at": _iso_kst(doc["last_verified_at"])},
                "after": {"last_verified_at": _iso_kst(new_verified_at)},
                "trace_id": trace_id,
            },
            ip,
        )
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id, policy=policy)

    summary = build_document(updated_doc, updated_versions, day, cycle, ctx=ctx, policy=policy)
    return AdminDocumentResponse(**summary.model_dump(), warnings=[], trace_id=trace_id)
