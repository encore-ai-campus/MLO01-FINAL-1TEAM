"""올릴 때 찾은 충돌 후보에 답하기: 목록 · 상세 · 맞음(쌍으로 등록) · 아님(두 줄이 그대로인 동안 다시 뜨지 않음).

답은 할 일의 행에 남음. 감사는 쌍을 등록한 것(`relation_update`, `task_id` 를 닮)과 글을 연 것(`doc_view`, `via: conflict`)만.
"""
from uuid import UUID

from rag_api.contracts.common import page_cursor, page_key
from rag_api.contracts.conflict_candidates import (CandidateDecisionResponse, ConflictCandidate, ConflictCandidateDetail, ConflictCandidateListResponse,
                                                   ConflictCandidateResponse)
from rag_api.documents.admin.access import _unseen_reason
from rag_api.documents.admin.common import _conflict
from rag_api.knowledge import pairs
from rag_api.knowledge.access import Keeper, lock_documents
from rag_api.knowledge.candidate_lines import details, documents_of, summary
from rag_api.knowledge.contracts import CLAUSE_MAX, CandidateApproveRequest, CandidateListQuery, ConflictCreateRequest, ConflictResponse
from rag_api.knowledge.tasks import decide, read_candidate, read_tasks, seen_sql, task_not_found
from rag_api.shared.access_audit import audit_later
from rag_api.shared.clauses import clauses_in
from rag_shared.knowledge_tasks import VERSION_PAIR
from rag_shared.policy.document_view import view_sql
from rag_shared.review_tasks import Decision
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header

_WAITING_SQL = """
SELECT v.raw_markdown, d.doc_id, d.security_level, d.allowed_depts, d.doc_type FROM document_version v JOIN document d ON d.doc_id = v.doc_id
WHERE v.version_id = ANY({versions}::uuid[]) AND v.version_status = 'pending_review' AND {where}
"""


async def list_candidates(keeper: Keeper, query: CandidateListQuery) -> ConflictCandidateListResponse:
    filters = Sql("t.target_type = $? AND t.status = 'pending'", (VERSION_PAIR,))
    if query.doc_id is not None:
        filters += Sql(" AND t.payload_json -> 'docs' @> to_jsonb($?::text)", (query.doc_id,))
    if key := page_key(query.cursor, query.page()):
        filters += Sql(" AND (t.created_at, t.task_id) < ($?, $?)", key)
    async with keeper.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        tasks = await read_tasks(conn, seen_sql(keeper.who.view, keeper.depts), filters, Sql("ORDER BY t.created_at DESC, t.task_id DESC LIMIT $?", (query.limit + 1,)))
        documents = await documents_of(conn, keeper.who.view, tasks, keeper.policy.departments)
    page = tasks[:query.limit]
    cursor = page_cursor(query.page(), page[-1]["created_at"], page[-1]["task_id"]) if len(tasks) > query.limit else None
    return ConflictCandidateListResponse(candidates=[ConflictCandidate(**summary(task, documents)) for task in page], next_cursor=cursor, trace_id=keeper.trace_id)


async def _shown(conn, keeper: Keeper, task: dict) -> tuple[ConflictCandidateDetail, dict]:
    [detail], opened = await details(conn, keeper.who.view, [task], keeper.policy.departments)
    return detail, opened


async def get_candidate(keeper: Keeper, task_id: UUID) -> ConflictCandidateResponse:
    async with keeper.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        task = await read_candidate(conn, keeper, task_id)
        detail, opened = await _shown(conn, keeper, task)
    for read in opened.values():
        audit_later(keeper.pool, keeper.trace_id, keeper.ctx.user_id, read.detail(keeper.ctx, keeper.trace_id), keeper.ip, action="doc_view")
    return ConflictCandidateResponse(**detail.model_dump(), status=task["status"], trace_id=keeper.trace_id)


async def _undecided(conn, keeper: Keeper, task_id: UUID) -> tuple[dict, bool]:
    """잠근 후보와, 올린 판이 아직 검수 대기인지. 대기 판은 그 판의 머리말로도 볼 수 있어야 함."""
    seen = seen_sql(keeper.who.view, keeper.depts, waiting=True) + Sql(" AND t.target_type = $?", (VERSION_PAIR,))
    if preview := await read_tasks(conn, seen, Sql("t.task_id = $?", (task_id,))):
        docs = preview[0]["payload"]["docs"]
        await lock_documents(conn, docs)
        await pairs.lock_conflict_pair(conn, docs)
    task = await read_candidate(conn, keeper, task_id, answering=True)
    if task["status"] != "pending":
        raise _conflict("CANDIDATE_DECIDED", "이미 답한 후보입니다.")
    sql, args = render(_WAITING_SQL, versions=[UUID(version) for version in task["payload"]["versions"].values()], where=view_sql(keeper.who.view))
    waiting = await conn.fetch(sql, *args)
    unseen = {row["doc_id"]: reason for row in waiting if (reason := _unseen_reason(keeper.who.view, row, split_header(row["raw_markdown"])[0]))}
    for doc_id, reason in unseen.items():
        keeper.audit_denial(doc_id, reason)
    if unseen:
        raise task_not_found()
    return task, bool(waiting)


async def approve_candidate(keeper: Keeper, task_id: UUID, body: CandidateApproveRequest) -> ConflictResponse:
    reason, warnings = keeper.checked(body.reason)
    async with keeper.writing() as conn:
        task, waiting = await _undecided(conn, keeper, task_id)
        if waiting:
            raise _conflict("NOT_PUBLISHED", "올린 판이 아직 검수 대기입니다. 승인된 뒤에 등록할 수 있습니다.")
        clauses = body.clauses or await _clauses(conn, keeper, task)
        asked = ConflictCreateRequest(doc_ids=task["payload"]["docs"], clauses=clauses, priority=body.priority, priority_doc_id=body.priority_doc_id, reason=reason)
        conflict_id = await pairs.register(conn, keeper, asked, task_id=task_id)
        await decide(conn, task_id, Decision("approved", keeper.ctx.user_id))
        return await pairs.response(conn, keeper, conflict_id, warnings)


async def _clauses(conn, keeper: Keeper, task: dict) -> list[str]:
    """찾은 두 줄이 든 조. 문서의 차례대로. 칸에 안 들어가게 많으면 문서 전체(빈 글)."""
    detail, _ = await _shown(conn, keeper, task)
    found = ["·".join(dict.fromkeys(clause for match in detail.matches for clause in clauses_in(match.lines[side].section_path))) for side in (0, 1)]
    return [clauses if len(clauses) <= CLAUSE_MAX else "" for clauses in found]


async def reject_candidate(keeper: Keeper, task_id: UUID, note: str | None) -> CandidateDecisionResponse:
    note, warnings = keeper.checked(note)
    async with keeper.writing() as conn:
        await _undecided(conn, keeper, task_id)
        await decide(conn, task_id, Decision("rejected", keeper.ctx.user_id), note)
    return CandidateDecisionResponse(task_id=task_id, status="rejected", warnings=warnings, trace_id=keeper.trace_id)
