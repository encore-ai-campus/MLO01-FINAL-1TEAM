"""지식의 할 일을 누가 보는지와 결정. 할 일의 꼴은 `rag_shared/knowledge_tasks.py`."""
import json
from datetime import date
from typing import NamedTuple
from uuid import UUID

from rag_api.knowledge.access import Depts, Keeper, lock_documents
from rag_shared.current_version import current_predicate, today_kst
from rag_shared.errors import ApiError
from rag_shared.knowledge_tasks import KIND_OF, VERSION_PAIR
from rag_shared.policy.document_view import Viewer, view_sql
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.review_tasks import Decision
from rag_shared.sql import Sql, render

_TASKS_SQL = """
SELECT t.task_id, t.task_type, t.target_type, t.target_id, t.reason, t.payload_json::text AS payload, t.status, t.decided_by, t.decision_note, t.decided_at, t.created_at
FROM review_task t WHERE t.task_type = ANY({kinds}::text[]) AND {seen}{filters}
{tail}
"""
# `seen_sql` 이 잇는 앞쪽 글
TASK_DOCS_SQL = """NOT EXISTS (SELECT FROM jsonb_array_elements_text(t.payload_json -> 'docs') AS n(doc_id) LEFT JOIN document d USING (doc_id)
                    LEFT JOIN document_version v ON v.version_id = d.current_version_id WHERE NOT coalesce("""
TASK_KEPT_SQL = " AND EXISTS (SELECT FROM jsonb_array_elements_text(t.payload_json -> 'docs') AS n(doc_id) JOIN document d USING (doc_id) WHERE d.dept_owner = ANY($?::text[]))"
_WAITING = """ OR EXISTS (SELECT FROM document_version w WHERE w.doc_id = d.doc_id AND w.version_id::text = t.payload_json -> 'versions' ->> d.doc_id
                                       AND w.version_status = 'pending_review')"""
_DECIDE_SQL = "UPDATE review_task SET status = $2, decided_by = $3, decision_note = $4, decided_at = now() WHERE task_id = $1"
TASK_DOCS_OF = "SELECT jsonb_array_elements_text(t.payload_json -> 'docs') FROM review_task t WHERE t.task_id = $? AND t.task_type = ANY($?::text[])"


def seen_sql(view: Viewer, depts: Depts = "all", today: date | None = None, *, waiting: bool = False) -> Sql:
    """할 일 `t` 가 보이는 조건 하나: 든 문서를 모두 볼 수 있고(관리 목록을 지나가는 예외를 쓰지 않음), A급이 아니고, 현행이고, 적힌 판이 지금 판이고,
    가운데 하나라도 맡은 부서(`depts`)의 것. 아니면 목록 · 번호 조회 어디에도 없고 숨은 것이 있다는 말도 없음. `waiting` 은 적힌 판이 검수 대기인 것도."""
    pinned = Sql("(") + current_predicate(today or today_kst()) + Sql(" AND coalesce(t.payload_json -> 'versions' ->> d.doc_id, d.current_version_id::text) = d.current_version_id::text")
    seen = Sql(TASK_DOCS_SQL) + pinned + Sql((_WAITING if waiting else "") + ") AND ") + view_sql(view) + Sql(" AND ") + derivable_sql() + Sql(", false))")
    if depts == "all":
        return seen
    return seen + Sql(TASK_KEPT_SQL, (list(depts),))


def _task(row) -> dict:
    return {**dict(row), "payload": json.loads(row["payload"])}


async def read_tasks(conn, seen: Sql, filters: Sql, tail: Sql = Sql("")) -> list[dict]:
    sql, args = render(_TASKS_SQL, kinds=sorted(set(KIND_OF.values())), seen=seen, filters=Sql(" AND ") + filters, tail=tail)
    return [_task(row) for row in await conn.fetch(sql, *args)]


async def read_candidate(conn, keeper: Keeper, task_id: UUID, *, answering: bool = False) -> dict:
    """볼 수 있는 충돌 후보 하나. 답할 때는 올린 판이 아직 검수 대기인 것도."""
    seen = seen_sql(keeper.who.view, keeper.depts, waiting=answering) + Sql(" AND t.target_type = $?", (VERSION_PAIR,))
    return await read_task(conn, keeper, Asked(task_id, seen), answering=answering)


class Asked(NamedTuple):
    task_id: UUID
    seen: Sql  # 이 화면에서 보이는 할 일


async def read_task(conn, keeper: Keeper, asked: Asked, *, answering: bool = False) -> dict:
    """볼 수 있는 할 일 하나. `answering` 이면 문서를 먼저 잠그고(워커와 같은 차례) 할 일을 잠가 다시 읽음. 없거나 못 보는 것은 같은 404."""
    wanted = Sql("t.task_id = $?", (asked.task_id,))
    rows = await read_tasks(conn, asked.seen, wanted)
    if rows and answering:
        await lock_documents(conn, rows[0]["payload"]["docs"])
        rows = await read_tasks(conn, asked.seen, wanted, Sql("FOR UPDATE OF t"))
    if not rows:
        raise await keeper.refuse_unseen(conn, Sql(TASK_DOCS_OF, (asked.task_id, sorted(set(KIND_OF.values())))), task_not_found())
    return rows[0]


def task_not_found() -> ApiError:
    return ApiError(404, "NOT_FOUND", "할 일을 찾을 수 없습니다.")


async def decide(conn, task_id: UUID, decision: Decision, note: str | None = None) -> None:
    """`note` 는 감사가 남지 않는 답(충돌 아님)일 때만."""
    await conn.execute(_DECIDE_SQL, task_id, *decision, note)
