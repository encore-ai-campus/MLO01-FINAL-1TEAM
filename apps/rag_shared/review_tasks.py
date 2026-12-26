"""문서 단위 검토 할 일(`review_task` 의 `doc_classify` · `quarterly_overdue`)을 열고 닫기. 문서의 검수 표시는 남은 할 일의 요약(경계 계약 4.16).

APP 과 PIPE 가 함께 씀. 부르는 쪽이 문서 행을 잠근 트랜잭션 안에서 부르고, 할 일을 바꾼 뒤 `refresh_flags` 로 표시를 맞춤.
"""
from typing import Literal
from uuid import UUID

DocTask = Literal["doc_classify", "quarterly_overdue"]  # 검수를 기다리는 판 · 분기 점검

OPEN_SQL = """
INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner, reason) VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (task_type, target_type, target_id) WHERE status = 'pending' DO NOTHING
"""
CLOSE_SQL = """
UPDATE review_task SET status = $4, decided_by = $5, decision_note = $6, decided_at = now()
WHERE task_type = $1 AND status = 'pending'
  AND ((target_type = 'document' AND target_id = $2) OR (target_type = 'document_version' AND target_id = $3))
"""
# 분류 할 일의 사유가 분기 점검보다 앞섬
FLAGS_SQL = """
WITH target(target_type, target_id) AS (
    SELECT 'document', $1::text
    UNION ALL SELECT 'document_version', version_id::text FROM document_version WHERE doc_id = $1 AND version_status = 'pending_review'
), top AS (
    SELECT CASE task_type WHEN 'doc_classify' THEN coalesce(reason, 'manual_review') ELSE task_type END AS reason
    FROM review_task JOIN target USING (target_type, target_id)
    WHERE status = 'pending' AND task_type IN ('doc_classify', 'quarterly_overdue')
    ORDER BY task_type = 'quarterly_overdue', created_at DESC LIMIT 1
)
UPDATE document SET is_admin_review_needed = EXISTS (SELECT FROM top), review_reason = (SELECT reason FROM top) WHERE doc_id = $1
"""


async def open_task(conn, task: DocTask, doc_id: str, dept_owner: str, *, version_id: UUID | None = None, reason: str | None = None) -> None:
    """`version_id` 가 있으면 그 판의 할 일, 없으면 문서의 할 일. 이미 열려 있으면 그대로 둠."""
    target = ("document", doc_id) if version_id is None else ("document_version", str(version_id))
    await conn.execute(OPEN_SQL, task, *target, dept_owner, reason)


async def close_task(conn, task: DocTask, doc_id: str, status: Literal["approved", "rejected", "revoked"], *, version_id: UUID | None = None,
                     by: UUID | None = None, note: str | None = None) -> None:
    """사람이 정했으면 `by`. `revoked` 는 사람이 정하지 않고 필요가 없어진 할 일."""
    await conn.execute(CLOSE_SQL, task, doc_id, None if version_id is None else str(version_id), status, by, note)


async def refresh_flags(conn, doc_id: str) -> None:
    await conn.execute(FLAGS_SQL, doc_id)
