"""신고 처리 PATCH(`api/feedback.md` 5절, 9경로 계획 B.2): 처리 상태 · 처리 메모 · Golden QA 후보 표시.

신고 행을 잠그고 바뀐 열만 한 문장으로 씀(`column_update`). 처리 4열 권한이 서버 DB 에 아직 없으면 그 문장만 503 이고
트랜잭션이 되돌아가 변경 · 감사가 없음. 처리 자체는 감사하지 않고, 응답 근거의 거부 감사만 커밋 뒤에 씀(상세와 같은 규칙).
"""
from datetime import datetime
from uuid import UUID

from rag_api.contracts.feedback_review import FeedbackUpdateRequest, FeedbackUpdateResponse
from rag_api.documents.admin.common import _conflict
from rag_api.feedback import detail
from rag_api.feedback.service import protect_texts
from rag_api.shared.column_update import RowUpdate, changed, update_changed
from rag_shared.cleanse import PII_BLOCK
from rag_shared.sql import Sql

FINAL = ("resolved", "dismissed")
NEXT = {"open": ("in_review", "resolved", "dismissed"), "in_review": ("resolved", "dismissed")}  # 끝 상태는 FEEDBACK_CLOSED


def requested_process(body: FeedbackUpdateRequest, note: str | None) -> dict:
    """보낸 처리 필드(상태 null 은 보내지 않은 것, 메모 null · 빈 글은 지움)."""
    requested = {"review_status": body.review_status} if body.review_status is not None else {}
    if "resolution_note" in body.model_fields_set:
        requested["resolution_note"] = note or None
    return requested


def process_changes(row, requested: dict, at: datetime, user_id: UUID) -> dict:
    """처리 상태 · 메모 중 바뀌는 열. 바뀌는 것이 있을 때만 좋아요 · 끝 상태 · 전이를 검사."""
    changes = changed(row, requested)
    if not changes:
        return changes
    if row["feedback_type"] == "like":
        raise _conflict("LIKE_NOT_REVIEWABLE", "좋아요는 처리 대상이 아닙니다.")
    if row["review_status"] in FINAL:
        raise _conflict("FEEDBACK_CLOSED", "끝난 신고의 처리 상태와 메모는 바꿀 수 없습니다.")
    status = changes.get("review_status")
    if status is not None and status not in NEXT[row["review_status"]]:
        raise _conflict("FEEDBACK_TRANSITION_INVALID", "이 처리 상태로 바꿀 수 없습니다.")
    if status in FINAL:
        changes |= {"resolved_by": user_id, "resolved_at": at}
    return changes


def golden_changes(row, wanted: bool | None, cited: list, at: datetime) -> dict:
    """후보 표시 변경. 켤 때 인용이 없거나 등급을 모르는 인용(계보 미확인 · 머리말 손상)이 있으면 409. 못 보는 A · B급은 받음."""
    if wanted is None or wanted == row["is_golden_candidate"]:
        return {}
    if wanted and not (cited and all(judgment.levels for *_, judgment in cited)):
        raise _conflict("GOLDEN_EVIDENCE_UNVERIFIED", "근거를 확인할 수 없는 신고는 Golden QA 후보로 표시할 수 없습니다.")
    return {"is_golden_candidate": wanted, "golden_candidate_at": at if wanted else None}


async def update_feedback(pool, feedback_id: UUID, body: FeedbackUpdateRequest, caller: detail.Caller) -> FeedbackUpdateResponse:
    texts, warnings = protect_texts({"resolution_note": body.resolution_note}, PII_BLOCK)
    async with pool.acquire() as conn, conn.transaction():
        loaded = await detail.load(conn, feedback_id, caller.ctx, lock=True)
        row, at = loaded.row, loaded.at
        changes = (process_changes(row, requested_process(body, texts["resolution_note"]), at, caller.ctx.user_id)
                   | golden_changes(row, body.is_golden_candidate, loaded.cited, at))
        where = Sql("feedback_id = $? AND created_at = $?", (row["feedback_id"], row["created_at"]))
        row |= await update_changed(conn, RowUpdate("answer_feedback", where, "신고 처리", caller.trace_id), row, changes)
    detail.audit_denials(pool, loaded, caller)
    return FeedbackUpdateResponse(**detail.detail_fields(loaded, caller.departments), warnings=warnings,
                                  trace_id=caller.trace_id)
