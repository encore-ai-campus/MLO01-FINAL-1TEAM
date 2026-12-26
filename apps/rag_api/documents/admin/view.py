"""문서 행과 판 목록 → 명세 §2 의 공통 문서 모양."""
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from rag_api.contracts.documents_admin import AdminDocument, CurrentVersionSummary, DocumentFlags, PendingVersionSummary
from rag_api.documents.admin.access import Access, _review_access, allowed_actions, valid_pending_doc_type
from rag_api.documents.admin.common import _classify_reason, _find_current, _find_pending, _to_kst
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.review_cycle import review_due_on
from rag_shared.source_check import approval_scope_fits
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import evaluate_review


def build_document(
    doc_row: Mapping[str, Any],
    versions: Sequence[Mapping[str, Any]],
    today: date,
    cycle: DocumentReviewCycle,
    *,
    who: Access | None = None,
    pending_meta: Mapping[str, Any] | None = None,
) -> AdminDocument:
    """문서 행 + 판 목록 → 명세 §2 공통 문서 모양. `who` 가 있으면 그 사람이 할 수 있는 일을 채움.
    `pending_meta` 는 부르는 쪽이 이미 읽은 대기 판의 머리말."""
    current_row = _find_current(doc_row, versions, today)
    pending_row = _find_pending(versions)

    current = (
        CurrentVersionSummary(
            version_id=current_row["version_id"],
            doc_version=current_row["doc_version"],
            effective_from=current_row["effective_from"],
            effective_to=current_row["effective_to"],
        )
        if current_row is not None
        else None
    )

    pending = None
    if pending_row is not None:
        p_meta = split_header(pending_row["head"])[0] if pending_meta is None else pending_meta
        rec_owner = p_meta.get("dept_owner")
        if not isinstance(rec_owner, str) or not rec_owner.strip():
            rec_owner = doc_row["dept_owner"]
        can_approve = approval_scope_fits(doc_row, p_meta)  # 문서 열람 값이 대기 판보다 넓으면 승인 접수가 409
        can_reject = True
        if who is not None:
            p_doc_type = valid_pending_doc_type(p_meta)
            uploaded_by = pending_row["uploaded_by"] if "uploaded_by" in pending_row else None
            # 검수 화면 권한(_review_access)에 막히는 대기 판은 버튼도 false(눌러도 404)
            reviewable = not _review_access(who.ctx, doc_row, pending_row, p_meta).blocked
            approvable = reviewable and can_approve
            can_approve = approvable and evaluate_review(
                who.workflow, who.ctx, doc_row, pending_doc_type=p_doc_type, uploaded_by=uploaded_by, action="approve").allowed
            can_reject = reviewable and evaluate_review(
                who.workflow, who.ctx, doc_row, pending_doc_type=p_doc_type, uploaded_by=uploaded_by, action="reject").allowed
        pending = PendingVersionSummary(
            version_id=pending_row["version_id"],
            doc_version=pending_row["doc_version"],
            review_reason=_classify_reason(p_meta, doc_row["review_reason"]),
            recommended_dept_owner=rec_owner,
            effective_from=pending_row["effective_from"],
            uploaded_at=_to_kst(pending_row["created_at"]),
            can_approve=can_approve,
            can_reject=can_reject,
            source_format=pending_row["source_format"],
            warnings=pending_row["convert_warnings"],
        )

    has_archived_or_expired = any(
        v["version_status"] == "archived"
        or (v["version_status"] == "active" and v["effective_to"] is not None and v["effective_to"] < today)
        for v in versions
    )
    if current_row is not None:
        state = "published"
    elif doc_row["is_abandoned"]:
        state = "abandoned"
    elif has_archived_or_expired:
        state = "unpublished"
    elif pending_row is not None:
        state = "review_new"
    elif versions and all(v["version_status"] == "rejected" for v in versions):
        state = "draft"
    else:
        state = "unpublished"

    verify_due_on: date | None = None
    expiring = False
    unverified = False
    if current_row is not None:
        verify_due_on = review_due_on({**doc_row, "created_at": current_row["created_at"], "head": current_row["head"]}, cycle)
        unverified = verify_due_on < today
        expiring = (
            current_row["effective_to"] is not None
            and current_row["effective_to"] <= today + timedelta(days=cycle.expiry_notice_days)
        )

    return AdminDocument(
        doc_id=doc_row["doc_id"],
        title=doc_row["title"],
        doc_type=doc_row["doc_type"],
        dept_owner=doc_row["dept_owner"],
        security_level=doc_row["security_level"],
        allowed_depts=list(doc_row["allowed_depts"]),
        is_discoverable=doc_row["is_discoverable"],
        state=state,
        current=current,
        pending=pending,
        review_reason=doc_row["review_reason"],
        last_verified_at=_to_kst(doc_row["last_verified_at"]),
        verify_due_on=verify_due_on,
        flags=DocumentFlags(expiring=expiring, unverified=unverified),
        allowed_actions=[] if who is None else allowed_actions(who, doc_row, pending=pending_row is not None),
        abandoned_at=_to_kst(doc_row["abandoned_at"]),
        updated_at=_to_kst(doc_row["updated_at"]),
    )
