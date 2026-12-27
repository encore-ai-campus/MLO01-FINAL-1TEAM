"""제 화면이 없는 할 일(부서에 추천한 문서, 바뀐 법을 가리키는 사규)을 보고 답하기. 충돌 후보와 "다시 확인"은 충돌 쌍의 경로에서 답함.

답은 할 일의 행에 남고, 문서의 열람 부서를 바꾼 답만 감사(`doc_acl_update`, `task_id` 를 닮)를 남김.
"""
from collections.abc import Mapping
from typing import Any, NamedTuple
from uuid import UUID

from rag_api.documents.admin.access import Access
from rag_api.documents.admin.acl import _commit_acl_change, inactive_added
from rag_api.documents.admin.common import _conflict, _fetch_managed, _to_kst
from rag_api.knowledge.access import Depts, Keeper
from rag_api.knowledge.task_contracts import Recommendation, RecommendedConcept, ReviewTaskResponse, TaskDecisionRequest, TaskDecisionResponse
from rag_api.knowledge.tasks import Asked, decide, read_task, read_tasks, seen_sql
from rag_api.laws.references import change_of
from rag_api.settings.ontology_admin import _concepts
from rag_shared.current_version import today_kst
from rag_shared.knowledge_tasks import DOCUMENT_DEPT, DOCUMENT_LAW
from rag_shared.policy.document_view import Reader
from rag_shared.policy.permission import Action
from rag_shared.policy.protection import is_open_to
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.review_tasks import Decision
from rag_shared.sql import Sql

ANSWERED_HERE = (DOCUMENT_DEPT, DOCUMENT_LAW)
TASK_TITLES_SQL = "SELECT d.doc_id, d.title, d.dept_owner FROM document d WHERE d.doc_id = ANY($1::text[])"


async def waiting(conn, who: Reader, depts: Depts, kind: str) -> list[dict]:
    """한 종류의 답 안 한 할 일 가운데 이 사람이 볼 수 있는 것(할 일 목록이 부름): 할 일의 칸 + `doc_id` · `title` · `dept_owner`."""
    return await _shown(conn, who, await read_tasks(conn, seen_sql(who.view, depts), Sql("t.task_type = $? AND t.status = 'pending'", (kind,)), Sql("ORDER BY t.created_at, t.task_id")))


async def _shown(conn, who: Reader, tasks: list[dict]) -> list[dict]:
    """`seen_sql` 을 지난 할 일에 문서의 제목 · 소관과, 추천이면 맞은 용어(`concepts`)를 붙임. 용어는 볼 수 있는 것만이고,
    하나도 없으면 까닭도 목적의 글로 냄: 용어로 맞았는데 목록이 비면 못 볼 용어가 있다는 말이 됨."""
    titles = {row["doc_id"]: dict(row) for row in await conn.fetch(TASK_TITLES_SQL, sorted({task["payload"]["docs"][0] for task in tasks}))}
    named = sorted({concept for task in tasks for concept in task["payload"].get("concepts", ())})
    seen = await _concepts(conn, who, Sql(" AND c.concept_id = ANY($?::text[])", (named,))) if named else []
    shown = []
    for task in tasks:
        concepts = [concept for concept in seen if concept["concept_id"] in task["payload"].get("concepts", ())]
        reason = "mission" if task["reason"] == "focus" and not concepts else task["reason"]
        shown.append(task | titles[task["payload"]["docs"][0]] | {"concepts": concepts, "reason": reason})
    return shown


def _recommendation(keeper: Keeper, task: Mapping[str, Any]) -> Recommendation:
    dept = task["payload"]["dept"]
    return Recommendation(dept_code=dept, dept_name=keeper.policy.departments.get(dept, dept),
                          concepts=[RecommendedConcept(concept_id=row["concept_id"], canonical_term=row["canonical_term"]) for row in task["concepts"]])


async def _read(conn, keeper: Keeper, task_id: UUID, *, answering: bool = False) -> dict:
    task = await read_task(conn, keeper, Asked(task_id, seen_sql(keeper.who.view, keeper.depts)), answering=answering)
    if task["target_type"] not in ANSWERED_HERE:
        raise _conflict("OTHER_SCREEN", "충돌 쌍의 화면에서 답하는 할 일입니다.")
    return task


async def get_task(keeper: Keeper, task_id: UUID) -> ReviewTaskResponse:
    async with keeper.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        [task] = await _shown(conn, keeper.who, [await _read(conn, keeper, task_id)])
        if task["target_type"] == DOCUMENT_LAW:
            about = {"law_change": await change_of(conn, task["payload"], task["reason"])}
        else:
            about = {"recommendation": _recommendation(keeper, task)}
        return ReviewTaskResponse(**{name: task[name] for name in ("task_id", "status", "reason", "doc_id", "title", "dept_owner")}, kind=task["task_type"],
                                  dept_name=keeper.policy.departments.get(task["dept_owner"], task["dept_owner"]), created_at=_to_kst(task["created_at"]), **about, trace_id=keeper.trace_id)


class Editor(NamedTuple):
    """답하는 사람의 문서 관리 권한. 할 일을 볼 수 있는지는 `Keeper` 가 정함."""
    who: Access
    cycle: DocumentReviewCycle
    note: str | None = None


async def _open_document(conn, pool, by: Editor, found: tuple) -> UUID | None:
    """추천한 부서를 문서의 열람 부서에 더함. 그새 이미 열렸으면 바꾸지 않음. 감사 번호."""
    task, doc, versions = found
    dept, depts = task["payload"]["dept"], list(doc["allowed_depts"])
    if not is_open_to(depts, dept):
        depts.append(dept)
    if any(await inactive_added(conn, doc, depts, doc["dept_owner"])):
        raise _conflict("DEPT_INACTIVE", "끈 부서에는 새로 열 수 없습니다.")
    changed = await _commit_acl_change(
        pool, conn, doc, versions, doc["security_level"], depts, doc["dept_owner"], doc["is_discoverable"], action="doc_acl_update", who=by.who,
        cycle=by.cycle, day=today_kst(), warnings=[], masked_reason=by.note, extra_detail={"task_id": str(task["task_id"])})
    return changed.audit_log_id


async def decide_task(keeper: Keeper, task_id: UUID, body: TaskDecisionRequest, editor: Editor) -> TaskDecisionResponse:
    """추천의 승인은 그 문서의 열람 값을 바꿀 수 있는 사람만(22차 78줄), 필요 없다는 답은 소관 부서장도. 법령은 승인이 "살펴봄", 반려가 "해당 없음"이고 문서는 안 바뀜."""
    note, warnings = keeper.checked(body.note)
    log_id = managed = None
    async with keeper.writing() as conn:
        task = await _read(conn, keeper, task_id)
        opens = body.decision == "approve" and task["target_type"] == DOCUMENT_DEPT
        if opens:  # 문서를 쓰려고 먼저 잠금: 읽기로 잠근 둘이 서로를 기다리지 않게
            managed = await _fetch_managed(keeper.pool, conn, editor.who, task["payload"]["docs"][0], Action.UPDATE_ACL)
        task = await _read(conn, keeper, task_id, answering=True)
        if task["status"] != "pending":
            raise _conflict("TASK_DECIDED", "이미 답한 할 일입니다.")
        if opens:
            log_id = await _open_document(conn, keeper.pool, editor._replace(note=note), (task, *managed))
        decision = Decision("approved" if body.decision == "approve" else "rejected", keeper.ctx.user_id)
        await decide(conn, task_id, decision, None if log_id else note)  # 감사가 남으면 까닭은 그 한 줄에
    return TaskDecisionResponse(task_id=task_id, status=decision.status, warnings=warnings, audit_log_id=log_id, trace_id=keeper.trace_id)
