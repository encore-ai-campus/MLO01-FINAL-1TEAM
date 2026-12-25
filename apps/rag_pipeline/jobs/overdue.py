"""분기 점검 할 일 열기 · 닫기(경계 계약 4.11 · 4.16, 계정 `rag_pipeline`).

점검 기한이 이번 분기 첫날보다 앞인 현행 문서에 할 일을 하나 열고, 현행 판이 없는 문서의 열린 점검은 닫음(닫힌 문서에서는 담당자가
확인할 수 없음). 날마다 돌아 며칠을 거른 뒤에도 한 번에 따라잡음. 주기를 늘려도 이미 열린 점검은 담당자가 확인해야 닫힘.
"""
from datetime import date

from rag_pipeline.jobs import JobConfigError, skip_failed
from rag_pipeline.review_flags import set_review_flags
from rag_shared.current_version import current_predicate, today_kst
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.review_cycle import review_due_on
from rag_shared.sql import Sql, render
from rag_shared.version_header import HEAD_CHARS
from rag_shared.workflow_policy import REVIEW_REASONS

OPEN_TASK = "task_type = 'quarterly_overdue' AND target_type = 'document' AND status = 'pending'"
# 아직 할 일이 없는 현행 문서
CANDIDATES_SQL = f"""
SELECT d.doc_id, d.doc_type, d.last_verified_at, v.created_at, left(v.raw_markdown, {{head}}) AS head
FROM document d JOIN document_version v ON v.doc_id = d.doc_id
WHERE {{current}} AND {{only}} AND NOT EXISTS (SELECT FROM review_task WHERE target_id = d.doc_id AND {OPEN_TASK})
ORDER BY d.doc_id
"""
# 할 일은 열려 있는데 현행 판이 없는 문서
ORPHANS_SQL = f"""
SELECT d.doc_id FROM document d
WHERE EXISTS (SELECT FROM review_task WHERE target_id = d.doc_id AND {OPEN_TASK})
  AND NOT EXISTS (SELECT FROM document_version v WHERE v.doc_id = d.doc_id AND {{current}}) AND {{only}}
ORDER BY d.doc_id
"""
LOCK_SQL = "SELECT doc_id, dept_owner, is_admin_review_needed, review_reason FROM document WHERE doc_id = $1 FOR UPDATE"
OPEN_SQL = "INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner) VALUES ('quarterly_overdue', 'document', $1, $2)"
REVOKE_SQL = f"UPDATE review_task SET status = 'revoked', decided_at = now() WHERE target_id = $1 AND {OPEN_TASK}"


def quarter_start(day: date) -> date:
    return date(day.year, (day.month - 1) // 3 * 3 + 1, 1)


async def _overdue(conn, cycle: DocumentReviewCycle, today: date, only: Sql) -> list[str]:
    sql, args = render(CANDIDATES_SQL, head=HEAD_CHARS, current=current_predicate(today), only=only)
    return [r["doc_id"] for r in await conn.fetch(sql, *args)
            if review_due_on(r["doc_type"], r["last_verified_at"], r["created_at"], r["head"], cycle) < quarter_start(today)]


async def _orphans(conn, cycle: DocumentReviewCycle, today: date, only: Sql) -> list[str]:
    sql, args = render(ORPHANS_SQL, current=current_predicate(today), only=only)
    return [r["doc_id"] for r in await conn.fetch(sql, *args)]


async def _open(conn, document) -> None:
    await conn.execute(OPEN_SQL, document["doc_id"], document["dept_owner"])


async def _revoke(conn, document) -> None:
    await conn.execute(REVOKE_SQL, document["doc_id"])


async def _apply(conn, find, change, doc_id: str, cycle: DocumentReviewCycle, today: date) -> bool:
    """문서 하나: 할 일과 문서 표시를 한 트랜잭션에서. 문서 행을 먼저 잠그고(담당자 확인 · 반려와 같은 차례) 아직 대상인지 다시 봄."""
    async with conn.transaction():
        document = await conn.fetchrow(LOCK_SQL, doc_id)
        if not await find(conn, cycle, today, Sql("d.doc_id = $?", (doc_id,))):
            return False
        await change(conn, document)
        reason = document["review_reason"]
        await set_review_flags(conn, document, reason if reason in REVIEW_REASONS else None)  # 다른 사유가 있으면 그 사유가 앞섬
        return True


async def quarterly_overdue(conn, tally) -> None:
    """`done` 은 열거나 닫은 할 일 수. 사람이 한 일이 아니라 이벤트 로그에 쓰지 않음."""
    try:
        cycle = await read_policy(conn, "document_review_cycle")
    except ValueError:
        raise JobConfigError("document_review_cycle 설정 값이 틀립니다") from None
    today = today_kst()
    for find, change in ((_orphans, _revoke), (_overdue, _open)):
        for doc_id in await find(conn, cycle, today, Sql("TRUE")):
            with skip_failed(conn, tally):
                tally.done += await _apply(conn, find, change, doc_id, cycle, today)
