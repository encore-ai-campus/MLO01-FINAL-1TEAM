"""규정 충돌 쌍의 등록 · 고치기 · 확인 · 거두기 · 목록.

- 쌍 하나 = `knowledge_assertion` 두 줄(`conflictsWith` · `manual` · 근거 판 없음): 줄마다 출처 문서의 열람 범위를 물려받으므로 한 줄로 둘 수 없다.
  문서 번호가 앞인 줄의 번호가 쌍의 번호. 제목은 저장하지 않는다.
- 우선순위는 쌍마다 정한 것만 저장하고, 안 정했으면 칸을 비워 회사 설정을 따라간다. 정하려면 두 문서의 소관을 모두 맡아야 한다:
  한 부서의 장이 자기 규정을 다른 부서나 전사 규정보다 위로 올리지 못하게(원문 없음).
- 못 보거나 현행이 아니거나 A급인 문서는 없는 문서와 같은 422, 못 보는 쌍은 없는 쌍과 같은 404.
"""
import json
from collections.abc import Sequence
from typing import Any, NamedTuple
from uuid import UUID, uuid4

import asyncpg

from rag_api.contracts.common import page_cursor, page_key
from rag_api.documents.admin.common import _conflict
from rag_api.knowledge.access import CONFLICTS_WITH, Keeper, lock_documents
from rag_api.knowledge.contracts import (AppliedPriority, Conflict, ConflictCreateRequest, ConflictListQuery, ConflictListResponse, ConflictResponse,
                                         ConflictUpdateRequest, PairDocument, PairTerms)
from rag_api.knowledge.relations import LOCK_ROWS_SQL, apply_revoke
from rag_api.knowledge.tasks import seen_sql
from rag_api.knowledge_engine.conflict_priority import ARROW, Pair, Side, can_be_each_own, guidance, rule_on
from rag_api.shared.clauses import clauses_in, compact
from rag_shared.concept_input import invalid
from rag_shared.current_version import current_predicate, today_kst
from rag_shared.errors import NOT_ALLOWED, ApiError
from rag_shared.knowledge_tasks import CONFLICT_PAIR, KIND, close_candidates_between, close_rechecks, pair_row_sql, registered_sql
from rag_shared.policy.document_view import view_sql
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.review_tasks import Decision
from rag_shared.sql import Sql, render

WHOLE_DOCUMENT = "문서 전체"  # 한쪽만 조항을 적었을 때 카드에서 다른 쪽
_DOCS_SQL = """
SELECT d.doc_id, d.title, d.dept_owner, d.security_level, d.allowed_depts
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE d.doc_id = ANY({doc_ids}::text[]) AND {where}
"""
_SECTIONS_SQL = """
SELECT DISTINCT c.doc_id, c.section_path FROM chunk c JOIN document d ON d.doc_id = c.doc_id AND d.current_version_id = c.version_id
WHERE c.doc_id = ANY({doc_ids}::text[]) AND {where}
"""
CONFLICT_PAIRS_SQL = """
SELECT a.assertion_id, b.assertion_id AS mate_id, a.condition_json::text AS terms, a.clause_ref, b.clause_ref AS other_clause_ref, a.status,
       a.is_active AND b.is_active AS is_active, a.created_at,
       {doc_a}::text AS doc, {doc_b}::text AS other_doc,
       coalesce({current_a}, false) AS is_current, coalesce({current_b}, false) AS other_is_current,
       EXISTS (SELECT FROM review_task t WHERE t.task_type = {task} AND t.target_type = {recheck} AND t.target_id = a.assertion_id::text
                 AND t.status = 'pending' AND {task_seen}) AS recheck
FROM knowledge_assertion a
JOIN knowledge_assertion b ON {pair_b} AND b.subject_key = a.object_key AND b.object_key = a.subject_key
                          AND b.status = a.status AND b.approved_at IS NOT DISTINCT FROM a.approved_at
JOIN document da ON da.doc_id = a.subject_key LEFT JOIN document_version va ON va.version_id = da.current_version_id
JOIN document db ON db.doc_id = a.object_key LEFT JOIN document_version vb ON vb.version_id = db.current_version_id
WHERE {pair_a} AND a.subject_key COLLATE "C" < a.object_key COLLATE "C"
  AND {seen_a} AND {seen_b}{filters}
{tail}
"""
_EXISTING_SQL = """
SELECT ka.assertion_id, ka.is_active FROM knowledge_assertion ka
WHERE {registered} AND ((ka.subject_key, ka.object_key) = ({a}, {b}) OR (ka.subject_key, ka.object_key) = ({b}, {a})) ORDER BY ka.subject_key COLLATE "C"
"""
PAIR_INSERT_SQL = """
INSERT INTO knowledge_assertion (assertion_id, relation_type, subject_key, subject_name, object_key, object_name, condition_json, clause_ref, source_doc_id,
                                 security_level, allowed_depts, source_type, status, approved_by, approved_at)
SELECT u.id, 'conflictsWith', u.own, u.own, u.other, u.other, u.terms, u.clause, u.own, d.security_level, d.allowed_depts, 'manual', 'approved', $6, now()
FROM unnest($1::uuid[], $2::text[], $3::text[], $4::jsonb[], $5::text[]) WITH ORDINALITY AS u(id, own, other, terms, clause, n)
JOIN document d ON d.doc_id = u.own ORDER BY u.n
"""
_UPDATE_SQL = """
UPDATE knowledge_assertion ka SET condition_json = u.terms, clause_ref = u.clause, is_active = TRUE, approved_by = $4, approved_at = now()
FROM unnest($1::uuid[], $2::jsonb[], $3::text[]) AS u(id, terms, clause) WHERE ka.assertion_id = u.id
"""


def _document(alias: str) -> Sql:
    keys = ("doc_id", "title", "dept_owner", "security_level", "allowed_depts")
    return Sql(f"jsonb_build_object({', '.join(f"'{key}', {alias}.{key}" for key in keys)})")


# --- 읽기 -----------------------------------------------------------------------------------------------------


def _pair(row) -> Pair:
    """저장된 두 줄 → 우선순위 판정이 보는 쌍."""
    docs, terms = [json.loads(row["doc"]), json.loads(row["other_doc"])], json.loads(row["terms"])
    sides = tuple(Side(doc["doc_id"], doc["title"], doc["dept_owner"], doc["security_level"], tuple(doc["allowed_depts"])) for doc in docs)
    return Pair(sides, (row["clause_ref"] or "", row["other_clause_ref"] or ""), terms.get("priority"), terms.get("priority_doc_id"))


async def _read(conn, keeper: Keeper, filters: Sql, tail: Sql = Sql("")) -> list[dict]:
    """두 문서를 모두 볼 수 있고 하나라도 맡은 쌍. A급이 든 쌍은 누구에게도 없음."""
    today, view = today_kst(), keeper.who.view
    if keeper.depts != "all":
        filters += Sql(" AND (da.dept_owner = ANY($?::text[]) OR db.dept_owner = ANY($?::text[]))", (list(keeper.depts), list(keeper.depts)))
    sql, args = render(CONFLICT_PAIRS_SQL, task=KIND, recheck=CONFLICT_PAIR, pair_a=pair_row_sql("a"), pair_b=pair_row_sql("b"),
                       doc_a=_document("da"), doc_b=_document("db"), current_a=current_predicate(today, "da", "va"), current_b=current_predicate(today, "db", "vb"), task_seen=seen_sql(view, keeper.depts, today),
                       seen_a=view_sql(view, "da") + Sql(" AND ") + derivable_sql("da"), seen_b=view_sql(view, "db") + Sql(" AND ") + derivable_sql("db"),
                       filters=filters, tail=tail)
    return [{**dict(row), "pair": _pair(row)} for row in await conn.fetch(sql, *args)]


def _shown(keeper: Keeper, row: dict) -> dict:
    pair: Pair = row["pair"]
    documents = [PairDocument(doc_id=side.doc_id, title=side.title, dept_owner=side.dept_owner, dept_name=keeper.policy.names([side.dept_owner]), clause=clause, is_current=current)
                 for side, clause, current in zip(pair.sides, pair.clauses, (row["is_current"], row["other_is_current"]))]
    doc_id, text = guidance(pair, keeper.policy)
    return {"conflict_id": row["assertion_id"], "documents": documents, "priority": pair.priority or "setting", "priority_doc_id": pair.priority_doc_id,
            "applied": AppliedPriority(doc_id=doc_id, text=text), "status": row["status"], "is_active": row["is_active"], "recheck": row["recheck"]}


async def registered_ids(conn, keeper: Keeper, conflict_ids: list[UUID]) -> set[UUID]:
    """이 가운데 이 사람의 목록에 나오는 등록된 쌍."""
    if not conflict_ids:
        return set()
    return {row["assertion_id"] for row in await _read(conn, keeper, Sql(" AND a.status = 'approved' AND a.assertion_id = ANY($?::uuid[])", (conflict_ids,)))}


async def _one(conn, keeper: Keeper, conflict_id: UUID) -> dict:
    rows = await _read(conn, keeper, Sql(" AND a.assertion_id = $?", (conflict_id,)))
    if not rows:
        ends = Sql("SELECT unnest(ARRAY[ka.subject_key, ka.object_key]) FROM knowledge_assertion ka WHERE ka.assertion_id = $? AND ", (conflict_id,)) + pair_row_sql("ka")
        raise await keeper.refuse_unseen(conn, ends, ApiError(404, "NOT_FOUND", "충돌 쌍을 찾을 수 없습니다."))
    return rows[0]


async def response(conn, keeper: Keeper, conflict_id: UUID, warnings: Sequence[str] = ()) -> ConflictResponse:
    row = await _one(conn, keeper, conflict_id)
    pair = row["pair"]
    undecided = ["PRIORITY_UNDECIDED"] if pair.priority is None and rule_on(pair, keeper.policy.default).kind == "ask_owner" else []
    return ConflictResponse(**_shown(keeper, row), warnings=[*warnings, *undecided], trace_id=keeper.trace_id)


async def list_conflicts(keeper: Keeper, query: ConflictListQuery) -> ConflictListResponse:
    filters = Sql(" AND a.status = $?", (query.status,))
    if query.doc_id is not None:
        filters += Sql(" AND $? IN (a.subject_key, a.object_key)", (query.doc_id,))
    if key := page_key(query.cursor, query.page()):
        filters += Sql(" AND (a.created_at, a.assertion_id) < ($?, $?)", key)
    async with keeper.pool.acquire() as conn:
        rows = await _read(conn, keeper, filters, Sql("ORDER BY a.created_at DESC, a.assertion_id DESC LIMIT $?", (query.limit + 1,)))
    page = rows[:query.limit]
    cursor = page_cursor(query.page(), page[-1]["created_at"], page[-1]["assertion_id"]) if len(rows) > query.limit else None
    return ConflictListResponse(conflicts=[Conflict(**_shown(keeper, row)) for row in page], next_cursor=cursor, trace_id=keeper.trace_id)


# --- 쓰기 -----------------------------------------------------------------------------------------------------


def _open_to(keeper: Keeper) -> Sql:
    return current_predicate(today_kst()) + Sql(" AND ") + view_sql(keeper.who.view) + Sql(" AND ") + derivable_sql()


async def _sides(conn, keeper: Keeper, doc_ids: Sequence[str]) -> tuple[Side, Side]:
    """잠근 두 문서(번호 순). 하나라도 볼 수 있는 현행이 아니거나 A급이면 422. 볼 수 없는 문서는 잠그지 않음: 누가 고치는 중이면 기다린 시간으로 있다는 것이 드러남."""
    sql, args = render(_DOCS_SQL, doc_ids=list(doc_ids), where=_open_to(keeper))
    rows = await conn.fetch(sql, *args)
    if len(rows) == 2:
        await lock_documents(conn, doc_ids)
        rows = await conn.fetch(sql, *args)
    if len(rows) != 2:
        raise await keeper.refuse_unseen(conn, Sql("SELECT unnest($?::text[])", (list(doc_ids),)), invalid("doc_ids", "볼 수 있는 현행 문서 둘을 고르세요."))
    found = {row["doc_id"]: Side(row["doc_id"], row["title"], row["dept_owner"], row["security_level"], tuple(row["allowed_depts"])) for row in rows}
    return tuple(found[doc_id] for doc_id in sorted(found))


def _check_keeper(keeper: Keeper, sides: Sequence[Side], *, sets_priority: bool) -> None:
    kept = [keeper.keeps(side.dept_owner) for side in sides]
    if not (all(kept) if sets_priority else any(kept)):
        raise ApiError(403, "ROLE_REQUIRED", NOT_ALLOWED)


async def _checked_clauses(conn, keeper: Keeper, sides: Sequence[Side], clauses: Sequence[str]) -> tuple[str, str]:
    """그 문서의 지금 조각에 있는 조만: 카드와 LLM 에 그대로 가는 글이라, 자유롭게 적으면 우선순위를 정할 수 없는 사람이 말로 정할 수 있음."""
    known: dict[str, set[str]] = {side.doc_id: set() for side in sides}
    sql, args = render(_SECTIONS_SQL, doc_ids=list(known), where=view_sql(keeper.who.view) + Sql(" AND ") + derivable_sql())
    for row in await conn.fetch(sql, *args):
        known[row["doc_id"]].update(clauses_in(row["section_path"]))
    checked = []
    for side, text in zip(sides, clauses):
        asked = [compact(part) for part in text.replace(",", "·").split("·") if part.strip()]
        if not known[side.doc_id].issuperset(asked):
            raise invalid("clauses", "그 문서에 있는 조항만 적을 수 있습니다.")
        checked.append("·".join(dict.fromkeys(asked)))
    return tuple(checked)


def _with_priority(sides: tuple[Side, Side], clauses: tuple[str, str], terms: PairTerms) -> Pair:
    if (terms.priority == "document") != (terms.priority_doc_id is not None) or terms.priority_doc_id not in (None, *(side.doc_id for side in sides)):
        raise invalid("priority_doc_id", "priority 가 document 일 때만, 두 문서 가운데 하나를 적으세요.")
    if terms.priority == "each_own" and not can_be_each_own(*sides):
        raise invalid("priority", "each_own 은 소관이 서로 다르고 전사 공통이 끼지 않은 두 문서에만 정할 수 있습니다.")
    return Pair(sides, clauses, None if terms.priority == "setting" else terms.priority, terms.priority_doc_id)


def _stored(pair: Pair) -> tuple[list[str], list[str | None]]:
    """두 줄의 `condition_json` 과 `clause_ref`. 줄마다 자기 조항이 앞."""
    named = [clause or WHOLE_DOCUMENT for clause in pair.clauses] if any(pair.clauses) else []
    priority = {key: value for key, value in (("priority", pair.priority), ("priority_doc_id", pair.priority_doc_id)) if value is not None}
    return [json.dumps({"clause_pair": ARROW.join(clauses), **priority}, ensure_ascii=False) for clauses in (named, named[::-1])], [clause or None for clause in pair.clauses]


def _values(pair: Pair) -> dict[str, Any]:
    return {"clauses": list(pair.clauses), "priority": pair.priority or "setting", "priority_doc_id": pair.priority_doc_id}


def _detail(pair: Pair, conflict_id: UUID, change: dict[str, Any]) -> dict:
    return {"relation_type": CONFLICTS_WITH, "assertion_id": str(conflict_id), "doc_id": pair.sides[0].doc_id, "other_doc_id": pair.sides[1].doc_id, **change}


async def _existing(conn, sides: Sequence[Side]) -> list:
    """이 두 문서의 등록된 줄(번호 순 문서의 차례). A급이었다가 내려와 꺼져 있을 수 있음."""
    a, b = (side.doc_id for side in sides)
    sql, args = render(_EXISTING_SQL, a=a, b=b, registered=registered_sql("ka"))
    if rows := await conn.fetch(sql, *args):
        await conn.execute(LOCK_ROWS_SQL, [row["assertion_id"] for row in rows])
        rows = await conn.fetch(sql, *args)
    return rows


async def lock_conflict_pair(conn, doc_ids: Sequence[str]) -> None:
    """같은 문서 쌍의 충돌 등록 · 후보 승인이 `knowledge_assertion` 과 `review_task` 를 엇갈려 잠그지 않게 직렬화."""
    d1, d2 = sorted(doc_ids)
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"conflict-pair:{d1}:{d2}")


async def register(conn, keeper: Keeper, body: ConflictCreateRequest, *, task_id: UUID | None = None) -> UUID:
    """부르는 쪽 트랜잭션 안의 등록. `body.reason` 은 개인정보를 이미 본 글, `task_id` 는 이것으로 답하는 충돌 후보."""
    if body.doc_ids[0] == body.doc_ids[1]:
        raise invalid("doc_ids", "서로 다른 두 문서를 고르세요.")
    sides = await _sides(conn, keeper, body.doc_ids)
    await lock_conflict_pair(conn, [side.doc_id for side in sides])
    _check_keeper(keeper, sides, sets_priority=body.priority != "setting")
    clauses = dict(zip(body.doc_ids, body.clauses or ("", "")))
    pair = _with_priority(sides, await _checked_clauses(conn, keeper, sides, [clauses[side.doc_id] for side in sides]), body)
    terms, refs = _stored(pair)
    rows = await _existing(conn, sides)
    if rows and all(row["is_active"] for row in rows):
        raise _conflict("CONFLICT_EXISTS", "이미 등록한 쌍입니다.")
    if rows:
        ids = [row["assertion_id"] for row in rows]
        await conn.execute(_UPDATE_SQL, ids, terms, refs, keeper.ctx.user_id)
    else:
        ids, docs = [uuid4(), uuid4()], [side.doc_id for side in sides]
        try:
            await conn.execute(PAIR_INSERT_SQL, ids, docs, docs[::-1], terms, refs, keeper.ctx.user_id)
        except asyncpg.UniqueViolationError:  # 같은 때 다른 사람이 먼저
            raise _conflict("CONFLICT_EXISTS", "이미 등록한 쌍입니다.") from None
    decided = Decision("revoked", keeper.ctx.user_id)
    await close_rechecks(conn, [str(ids[0])], decided)
    await close_candidates_between(conn, [side.doc_id for side in sides], decided, but=task_id)
    detail = _detail(pair, ids[0], {"op": "create", "before": None, "after": _values(pair), "reason": body.reason})
    await keeper.record(conn, "relation_update", detail | ({"task_id": str(task_id)} if task_id else {}))
    return ids[0]


async def create_conflict(keeper: Keeper, body: ConflictCreateRequest) -> ConflictResponse:
    reason, warnings = keeper.checked(body.reason)
    async with keeper.writing() as conn:
        return await response(conn, keeper, await register(conn, keeper, body.model_copy(update={"reason": reason})), warnings)


async def _locked(conn, keeper: Keeper, conflict_id: UUID) -> dict:
    row = await _one(conn, keeper, conflict_id)
    await lock_documents(conn, row["pair"].doc_ids)
    await conn.execute(LOCK_ROWS_SQL, [row["assertion_id"], row["mate_id"]])
    row = await _one(conn, keeper, conflict_id)
    if row["status"] != "approved":
        raise _conflict("CONFLICT_REVOKED", "거둔 쌍입니다.")
    return row


class Answer(NamedTuple):
    pair: Pair
    reason: str | None


async def _still_holds(conn, keeper: Keeper, row: dict, answer: Answer) -> None:
    """쌍이 아직 맞다는 답: 바뀐 것을 저장하고, A급이었다가 꺼져 있으면 다시 켜고, 열린 "다시 확인"을 닫음. 바뀐 것이 없으면 감사도 없고 적은 글은 닫는 할 일에 남음."""
    pair, reason = answer
    before, after = _values(row["pair"]) | {"is_active": row["is_active"]}, _values(pair) | {"is_active": True}
    changed = [key for key in after if before[key] != after[key]]
    if changed:
        await conn.execute(_UPDATE_SQL, [row["assertion_id"], row["mate_id"]], *_stored(pair), keeper.ctx.user_id)
        await keeper.record(conn, "relation_update", _detail(pair, row["assertion_id"], {
            "op": "update", "before": {key: before[key] for key in changed}, "after": {key: after[key] for key in changed}, "reason": reason}))
    closed = await close_rechecks(conn, [str(row["assertion_id"])], Decision("approved", keeper.ctx.user_id), None if changed else reason)
    kept = bool(changed) or closed
    if reason is not None and not kept:  # 적은 글을 말없이 버리지 않음
        raise _conflict("NO_OPEN_RECHECK", "바뀐 것도 열린 \"다시 확인\"도 없어 적은 글을 남길 자리가 없습니다.")


async def update_conflict(keeper: Keeper, conflict_id: UUID, body: ConflictUpdateRequest) -> ConflictResponse:
    reason, warnings = keeper.checked(body.reason)
    async with keeper.writing() as conn:
        row = await _locked(conn, keeper, conflict_id)
        pair: Pair = row["pair"]
        if body.clauses is not None:
            pair = Pair(pair.sides, await _checked_clauses(conn, keeper, pair.sides, body.clauses), pair.priority, pair.priority_doc_id)
        if body.priority is not None or body.priority_doc_id is not None:
            pair = _with_priority(pair.sides, pair.clauses, body)
        _check_keeper(keeper, pair.sides, sets_priority=(pair.priority, pair.priority_doc_id) != (row["pair"].priority, row["pair"].priority_doc_id))
        await _still_holds(conn, keeper, row, Answer(pair, reason))
        return await response(conn, keeper, conflict_id, warnings)


async def confirm_conflict(keeper: Keeper, conflict_id: UUID, note: str | None) -> ConflictResponse:
    note, warnings = keeper.checked(note)
    async with keeper.writing() as conn:
        row = await _locked(conn, keeper, conflict_id)
        await _still_holds(conn, keeper, row, Answer(row["pair"], note))
        return await response(conn, keeper, conflict_id, warnings)


async def revoke_conflict(keeper: Keeper, conflict_id: UUID, reason: str) -> ConflictResponse:
    reason, warnings = keeper.checked(reason)
    async with keeper.writing() as conn:
        await _locked(conn, keeper, conflict_id)
        await apply_revoke(conn, keeper, conflict_id, reason)
        return await response(conn, keeper, conflict_id, warnings)
