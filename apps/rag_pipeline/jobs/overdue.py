"""분기 점검 할 일 열기 · 닫기(경계 계약 4.11 · 4.16, 계정 `rag_pipeline`).

규칙 하나: 점검 할 일은 지금 기한이 이번 분기 첫날보다 앞인 현행 문서에만 열려 있음. 어긋난 문서를 찾아 열거나 닫으므로, 개정판을
게시했거나 회사가 주기를 늘렸거나 현행 판이 없어진 문서의 점검은 닫힘. 날마다 돌아 며칠을 거른 뒤에도 한 번에 따라잡음.
"""
from dataclasses import dataclass
from datetime import date, datetime, time
from functools import partial

from rag_pipeline.jobs import for_each, job_setting
from rag_pipeline.review_flags import set_review_flags
from rag_shared.current_version import KST, current_predicate, today_kst
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.review_cycle import review_due_on, reviewed_before
from rag_shared.sql import Sql, render
from rag_shared.version_header import HEAD_CHARS
from rag_shared.workflow_policy import REVIEW_REASONS

OPEN_TASK = "task_type = 'quarterly_overdue' AND target_type = 'document' AND status = 'pending'"
# 할 일이 열려 있거나, 가장 짧은 주기로는 기한이 지났을 현행 문서. 나머지 문서의 원문은 읽지 않음. 현행 판이 없으면 `created_at` 이 비어 있음
CANDIDATES_SQL = f"""
SELECT * FROM (
    SELECT d.doc_id, d.doc_type, d.last_verified_at, v.created_at, left(v.raw_markdown, {{head}}) AS head,
           EXISTS (SELECT FROM review_task WHERE target_id = d.doc_id AND {OPEN_TASK}) AS opened
    FROM document d LEFT JOIN document_version v ON v.doc_id = d.doc_id AND {{current}}
    WHERE {{only}}) c
WHERE opened OR (created_at IS NOT NULL AND greatest(last_verified_at, created_at) < {{before}})
ORDER BY doc_id
"""
LOCK_SQL = "SELECT doc_id, dept_owner, is_admin_review_needed, review_reason FROM document WHERE doc_id = $1 FOR UPDATE"
OPEN_SQL = "INSERT INTO review_task (task_type, target_type, target_id, target_dept_owner) VALUES ('quarterly_overdue', 'document', $1, $2)"
REVOKE_SQL = f"UPDATE review_task SET status = 'revoked', decided_at = now() WHERE target_id = $1 AND {OPEN_TASK}"


def quarter_start(day: date) -> date:
    return date(day.year, (day.month - 1) // 3 * 3 + 1, 1)


@dataclass(frozen=True)
class Basis:
    """실행 하나가 처음에 읽어 끝까지 쓰는 것."""
    cycle: DocumentReviewCycle
    today: date


async def _mismatched(conn, basis: Basis, only: Sql) -> dict[str, bool]:
    """할 일이 규칙과 어긋난 문서 → 열려 있어야 하는지."""
    first_day = quarter_start(basis.today)
    before = datetime.combine(reviewed_before(basis.cycle, first_day), time(), KST)
    sql, args = render(CANDIDATES_SQL, head=HEAD_CHARS, current=current_predicate(basis.today), only=only, before=before)
    rows = await conn.fetch(sql, *args)
    due = {r["doc_id"]: r["created_at"] is not None and review_due_on(r, basis.cycle) < first_day for r in rows}
    return {r["doc_id"]: due[r["doc_id"]] for r in rows if due[r["doc_id"]] != r["opened"]}


async def _apply(conn, basis: Basis, doc_id: str) -> bool:
    """문서 하나: 할 일과 문서 표시를 한 트랜잭션에서. 문서 행을 먼저 잠그고(담당자 확인 · 반려와 같은 차례) 아직 어긋나 있는지 다시 봄."""
    async with conn.transaction():
        document = await conn.fetchrow(LOCK_SQL, doc_id)
        due = (await _mismatched(conn, basis, Sql("d.doc_id = $?", (doc_id,)))).get(doc_id)
        if due is None:
            return False
        if due:
            await conn.execute(OPEN_SQL, doc_id, document["dept_owner"])
        else:
            await conn.execute(REVOKE_SQL, doc_id)
        reason = document["review_reason"]
        await set_review_flags(conn, document, reason if reason in REVIEW_REASONS else None)  # 다른 사유가 있으면 그 사유가 앞섬
        return True


async def quarterly_overdue(conn, tally) -> None:
    """`done` 은 열거나 닫은 할 일 수. 사람이 한 일이 아니라 이벤트 로그에 쓰지 않음."""
    basis = Basis(await job_setting(conn, "document_review_cycle"), today_kst())
    await for_each(conn, tally, await _mismatched(conn, basis, Sql("TRUE")), partial(_apply, conn, basis))
