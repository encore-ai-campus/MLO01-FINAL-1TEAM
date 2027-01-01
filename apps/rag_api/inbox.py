"""할 일을 한 목록으로(서비스 기획서 v2.0 137줄 "통합 검토 작업함"). 승인 · 반려는 종류마다 있는 API 가 그대로 함.

볼 수 있는지는 여기서 정하지 않음: 종류마다 그 화면이 쓰는 판정을 부르고 결과만 잇는다. 볼 수 없는 할 일은 수도, 있다는 것도 알리지 않는다.
한 종류라도 못 읽으면 전체가 오류다(빠진 채로 내면 "할 일 없음"으로 읽힘).
"""
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText, csv_choices, page_cursor, page_key
from rag_api.documents.admin.access import Access, manageable_docs
from rag_api.documents.admin.common import OVERDUE_DOCS_SQL, WAITING_VERSIONS_SQL, _to_kst
from rag_api.documents.admin.queries import reviewable
from rag_api.feedback.review import PAGE_SQL, review_scope
from rag_api.knowledge import answers, pairs
from rag_api.knowledge.access import Keeper
from rag_api.knowledge.candidate_lines import documents_of
from rag_api.knowledge.tasks import read_tasks, seen_sql
from rag_api.settings.ontology_candidates import find_candidates, shown_candidate
from rag_shared.knowledge_tasks import CONFLICT_PAIR, VERSION_PAIR
from rag_shared.policy.document_view import can_view
from rag_shared.policy.features import Features
from rag_shared.policy.permission import Action, decide
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy, FeedbackState
from rag_shared.request_limits import page_size
from rag_shared.sql import Sql, render
from rag_shared.version_header import HEAD_CHARS, split_header


class ReviewTask(BaseModel):
    kind: str  # `SOURCES` 의 이름
    task_id: UUID  # 신고면 신고 번호, 할 일 줄이 없는 옛 대기 판이면 판 번호
    title: str | None
    dept_owner: str | None  # 신고와, 소관이 서로 다른 두 문서의 할 일은 없음
    reason: str | None  # 문서는 검수 사유, 신고는 신고 종류, 나머지는 그 할 일이 생긴 까닭
    doc_id: str | None = None
    version_id: UUID | None = None
    via: str | None = None  # 문서가 들어온 길(`document_intake.via`)
    conflict_id: UUID | None = None  # 등록한 충돌 쌍을 다시 확인하는 할 일이면 그 쌍. 없는 충돌 할 일은 아직 답하지 않은 후보
    created_at: datetime


class ReviewTaskList(BaseModel):
    tasks: list[ReviewTask]
    total: int = Field(description="거름에 맞는, 이 사람에게 보이는 할 일의 수(모든 쪽)")
    next_cursor: str | None
    trace_id: str


@dataclass(frozen=True)
class Inbox:
    """목록을 연 사람과, 이 요청에 고정한 회사 규칙."""
    who: Access
    features: Features
    feedback: FeedbackPolicy
    knowledge: Keeper  # 규정 충돌 화면이 받는 것과 같은 사람 · 맡은 부서
    title_chars: int  # 신고의 질문을 자르는 길이


Reader = Callable[[Any, Inbox, str], Awaitable[list[ReviewTask]]]


def _document_task(kind: str, row: Mapping[str, Any], inbox: Inbox) -> ReviewTask:
    title = row["title"] if can_view(inbox.who.reader.view, row) else None
    return ReviewTask(kind=kind, task_id=row["task_id"], title=title, dept_owner=row["dept_owner"], reason=row["reason"],
                      doc_id=row["doc_id"], version_id=row["version_id"], via=row.get("via"), created_at=_to_kst(row["created_at"]))


async def waiting_versions(conn, inbox: Inbox, kind: str) -> list[ReviewTask]:
    """문서 관리의 검수 목록(`view=review`)에 나오는 것과 같은 문서."""
    sql, args = render(WAITING_VERSIONS_SQL, scope=manageable_docs(inbox.who, review=True), head=HEAD_CHARS)
    rows = await conn.fetch(sql, *args)
    return [_document_task(kind, row, inbox) for row in rows if reviewable(inbox.who, row, row, split_header(row["head"])[0])]


async def overdue_documents(conn, inbox: Inbox, kind: str) -> list[ReviewTask]:
    """점검을 끝낼 수 있는 사람(확인하거나 내릴 수 있는 사람)에게."""
    sql, args = render(OVERDUE_DOCS_SQL, scope=manageable_docs(inbox.who, review=False))
    rows = await conn.fetch(sql, *args)
    return [_document_task(kind, row, inbox) for row in rows if any(decide(inbox.who.manage, action, row).allowed for action in (Action.VERIFY, Action.UNPUBLISH))]


def _term(payload: Mapping[str, Any], target_id: str) -> str:
    named = (payload.get(name) or {} for name in ("before", "values"))
    return next((values["canonical_term"] for values in named if values.get("canonical_term")), target_id)


async def candidates(conn, inbox: Inbox, kind: str) -> list[ReviewTask]:
    if not inbox.features.may("edit_dictionary"):
        return []
    rows = await find_candidates(conn, inbox.who.reader, Sql("AND t.status = 'pending' AND t.task_type = $?", (kind,)), Sql(""))
    return [ReviewTask(kind=kind, task_id=row["task_id"], title=_term(row["payload"], row["target_id"]), dept_owner=row["target_dept_owner"],
                       reason=row["reason"], created_at=row["created_at"]) for row in (shown_candidate(r, inbox.who.reader) for r in rows)]


async def reports(conn, inbox: Inbox, kind: str) -> list[ReviewTask]:
    """아직 아무도 끝내지 않은 신고. 신고 검수 목록과 같은 범위(맡은 부서가 없으면 아무것도 안 나옴). 제목은 질문의 앞부분."""
    waiting = [status for status in get_args(FeedbackState) if inbox.feedback.unhandled(status)]
    where = await review_scope(conn, inbox.features.depts("review_feedback"))
    where += Sql(" AND f.feedback_type <> 'like' AND f.review_status = ANY($?::text[])", (waiting,))
    sql, args = render(PAGE_SQL, where=where, ordering=Sql("f.created_at"), fetch_size=Sql("ALL"))
    return [ReviewTask(kind=kind, task_id=row["feedback_id"], title=row["query_text"][:inbox.title_chars], dept_owner=None,
                       reason=row["feedback_type"], created_at=_to_kst(row["created_at"])) for row in await conn.fetch(sql, *args)]


async def conflicts(conn, inbox: Inbox, kind: str) -> list[ReviewTask]:
    """답하지 않은 충돌 후보와, 다시 확인할 등록된 쌍. 후보 화면과 쌍 화면(`recheck`)에 나오는 것과 같은 것."""
    keeper = inbox.knowledge
    tasks = await read_tasks(conn, seen_sql(keeper.who.view, keeper.depts), Sql("t.status = 'pending' AND t.target_type = ANY($?::text[])", ([VERSION_PAIR, CONFLICT_PAIR],)))
    registered = await pairs.registered_ids(conn, keeper, [UUID(task["target_id"]) for task in tasks if task["target_type"] == CONFLICT_PAIR])
    documents = await documents_of(conn, keeper.who.view, tasks, {})
    found = []
    for task in tasks:
        conflict_id = UUID(task["target_id"]) if task["target_type"] == CONFLICT_PAIR else None
        if conflict_id is None or conflict_id in registered:
            sides = [documents[doc][0] for doc in task["payload"]["docs"]]
            owners = {side.dept_owner for side in sides}
            found.append(ReviewTask(kind=kind, task_id=task["task_id"], title=" ↔ ".join(side.title for side in sides), dept_owner=owners.pop() if len(owners) == 1 else None,
                                    reason=task["reason"], conflict_id=conflict_id, created_at=_to_kst(task["created_at"])))
    return found


async def documents_to_answer(conn, inbox: Inbox, kind: str) -> list[ReviewTask]:
    """부서에 추천한 문서와, 바뀐 법을 가리키는 사규. `GET /admin/v1/review-tasks/{task_id}` 가 여는 것과 같은 것."""
    rows = await answers.waiting(conn, inbox.knowledge.who, inbox.knowledge.depts, kind)
    return [ReviewTask(kind=kind, created_at=_to_kst(row["created_at"]), **{name: row[name] for name in ("task_id", "title", "dept_owner", "reason", "doc_id")}) for row in rows]


# 할 일의 종류를 더할 때는 여기에 한 줄. 이름은 `review_task.task_type`(신고만 제 표)
SOURCES: dict[str, Reader] = {
    "doc_classify": waiting_versions,
    "quarterly_overdue": overdue_documents,
    "ontology_candidate": candidates,
    "dict_candidate": candidates,
    "feedback": reports,
    "knowledge_candidate": conflicts,
    "dept_recommend": documents_to_answer,
    "law_impact": documents_to_answer,
}


class InboxQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Annotated[PgText, csv_choices(tuple(SOURCES))] | None = Field(default=None, description=f"{', '.join(SOURCES)} 중 쉼표로 구분한 목록. 없으면 모두")
    limit: page_size("concept_candidate_limit")  # 사전 후보 · 규정 충돌 목록과 같은 회사 설정(request_limits)
    cursor: PgText | None = None

    @property
    def kinds(self) -> list[str]:
        """차례는 `SOURCES` 대로: 같은 종류를 다른 차례로 적어도 같은 쪽."""
        return [kind for kind in SOURCES if self.kind is None or kind in self.kind.split(",")]

    def page(self) -> str:
        return f"review-tasks:{','.join(self.kinds)}"


async def list_tasks(pool, inbox: Inbox, query: InboxQuery) -> ReviewTaskList:
    """오래된 것부터. 건수까지 내려면 볼 수 있는지를 모두 봐야 하므로, 한 시점에 다 읽고 차례를 매긴 뒤 자름."""
    after = page_key(query.cursor, query.page())
    # shortcut: 쪽마다 모두 다시 읽음, 한 사람의 할 일이 수천 건을 넘으면 종류마다 앞부분만
    tasks: list[ReviewTask] = []
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        for kind in query.kinds:
            tasks += await SOURCES[kind](conn, inbox, kind)
    tasks.sort(key=_place)
    rest = [task for task in tasks if after is None or _place(task) > after]
    page = rest[:query.limit]
    cursor = page_cursor(query.page(), *_place(page[-1])) if len(rest) > len(page) else None
    return ReviewTaskList(tasks=page, total=len(tasks), next_cursor=cursor, trace_id=inbox.who.trace_id)


def _place(task: ReviewTask) -> tuple[datetime, UUID]:
    return task.created_at, task.task_id
