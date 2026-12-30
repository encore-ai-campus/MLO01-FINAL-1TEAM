"""문서의 검수 표시(`is_admin_review_needed` · `review_reason`)를 열린 할 일에서 다시 계산(경계 계약 4.16). 워커 · 복원 · 분기 점검이 씀."""


async def set_review_flags(conn, doc, classification_reason: str | None) -> None:
    """문서 행을 잠근 상태에서 분류 표시와 독립 분기 점검을 조정."""
    doc_id = doc["doc_id"]
    legacy_quarterly = doc["is_admin_review_needed"] and doc["review_reason"] == "quarterly_overdue"
    if legacy_quarterly:
        # Convert a core-era flag only when it is the sole record of the review.
        await conn.execute("""
            INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner)
            SELECT 'quarterly_overdue', 'document', $1::varchar, $2::varchar
            WHERE NOT EXISTS (
                SELECT 1 FROM review_task
                WHERE task_type='quarterly_overdue' AND target_type='document' AND target_id=$1
            )
            ON CONFLICT (task_type, target_type, target_id) WHERE status='pending' DO NOTHING
        """, doc_id, doc["dept_owner"])
    reason = classification_reason
    if reason is None and await conn.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM review_task
            WHERE task_type='quarterly_overdue' AND target_type='document' AND target_id=$1 AND status='pending'
        )
    """, doc_id):
        reason = "quarterly_overdue"
    await conn.execute("""
        UPDATE document SET is_admin_review_needed=$2, review_reason=$3 WHERE doc_id=$1
    """, doc_id, reason is not None, reason)
