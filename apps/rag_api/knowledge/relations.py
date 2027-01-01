"""지식 관계의 목록 · 거두기 · 되살리기(시나리오 v2.5 148줄, 13차 83줄: 지우지 않고 `revoked` 로 바로 막음). 충돌 쌍의 거두기도 여기 하나다.

- 읽는 쪽이 요청마다 `status` 와 `is_active` 를 PG 에서 보므로 바꾼 바로 뒤부터 답변과 흐름도에서 빠진다. 새 판에서도 거둔 채로 넣는 것은 `graph_sync`.
- 충돌 쌍은 두 줄이 한 짝: 어느 쪽 번호로 부르든 함께 바뀌고 감사는 한 줄.
"""
from uuid import UUID

import asyncpg

from rag_api.contracts.common import page_cursor, page_key
from rag_api.documents.admin.common import _conflict
from rag_api.knowledge.access import CONFLICTS_WITH, Keeper, lock_documents
from rag_api.knowledge.contracts import Relation, RelationEnd, RelationListQuery, RelationListResponse, RelationResponse
from rag_api.settings.ontology_admin import docs_sql
from rag_shared.age import RELATION_LABELS
from rag_shared.errors import ApiError
from rag_shared.knowledge_tasks import close_rechecks, pair_row_sql
from rag_shared.policy.document_view import view_sql
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.review_tasks import Decision
from rag_shared.sql import Sql, render

# 지금 판의 관계: 손으로 등록한 것이거나, 현행 판의 줄 가운데 가장 나중 것(되돌린 판에는 처음 게시한 때의 줄도 남아 있음)
_CURRENT = """(ka.evidence_version_id IS NULL OR (ka.evidence_version_id IS NOT DISTINCT FROM src.current_version_id AND NOT EXISTS (
    SELECT FROM knowledge_assertion newer WHERE newer.source_doc_id = ka.source_doc_id AND newer.evidence_version_id = ka.evidence_version_id
      AND newer.relation_type = ka.relation_type AND newer.subject_key = ka.subject_key AND newer.object_key = ka.object_key AND newer.object_reference_code IS NOT DISTINCT FROM ka.object_reference_code
      AND (newer.created_at, newer.assertion_id) > (ka.created_at, ka.assertion_id))))"""
# 목록에 나오는 줄: 충돌 쌍은 두 줄 가운데 하나만
LISTED = Sql(f'{_CURRENT} AND NOT ({pair_row_sql("ka").text} AND ka.subject_key COLLATE "C" > ka.object_key COLLATE "C")')
TURNED_ON = Sql(" AND ka.status = 'approved' AND ka.is_active")
# 양 끝 가운데 이 화면에서 볼 수 없는 문서({visible} 밖)가 있으면 줄째로 없음. 화면에서는 보이지만 열 수 없는 문서는 번호와 `restricted` 만(22차 82줄).
# 관계가 가리키는 번호의 문서가 없을 수도 있음(머리말에 적은 앞뒤 단계). `mate_id` 는 충돌 쌍의 짝 줄: 같은 때 같은 상태가 된 것
RELATIONS_SQL = """
SELECT ka.assertion_id, ka.relation_type, ka.subject_key, ka.object_key, ka.source_doc_id, ka.source_type, ka.clause_ref, ka.object_reference_code, ka.status, ka.is_active, ka.approved_by,
       ka.approved_at, ka.created_at, s.title AS subject_title, coalesce(NOT {subject_open}, false) AS subject_restricted,
       o.title AS object_title, coalesce(NOT {object_open}, false) AS object_restricted,
       {is_current} AS is_current,
       src.current_version_id IS NOT NULL AND {source_usable} AND coalesce({subject_usable}, true) AND coalesce({object_usable}, true)
           AND (ka.relation_type <> 'conflictsWith' OR o.current_version_id IS NOT NULL) AS usable,
       (SELECT m.assertion_id FROM knowledge_assertion m
        WHERE {pair_row} AND {mate_row} AND m.subject_key = ka.object_key AND m.object_key = ka.subject_key AND m.status = ka.status AND m.approved_at IS NOT DISTINCT FROM ka.approved_at) AS mate_id
FROM knowledge_assertion ka
JOIN document src ON src.doc_id = ka.source_doc_id
LEFT JOIN document s ON s.doc_id = ka.subject_key
LEFT JOIN document o ON o.doc_id = ka.object_key
WHERE NOT EXISTS (SELECT FROM document d WHERE d.doc_id IN (ka.source_doc_id, ka.subject_key, ka.object_key) AND NOT {visible}){filters}
{tail}
"""
_REVOKE_SQL = """
UPDATE knowledge_assertion SET status = 'revoked', is_active = FALSE, approved_by = $2, approved_at = now() WHERE assertion_id = ANY($1::uuid[])
"""
_RESTORE_SQL = """
UPDATE knowledge_assertion SET status = 'approved', is_active = TRUE, approved_by = $2, approved_at = now() WHERE assertion_id = ANY($1::uuid[])
"""
# 거두기는 읽을 때마다 PG 를 다시 봐서 바로 듣지만, 되살린 것을 그래프 저장소에 다시 넣는 것은 밤 작업 `prune_graph`. 충돌 쌍은 늘 PG 에서 읽어 바로 나옴
IN_GRAPH = RELATION_LABELS.keys() - {CONFLICTS_WITH}
RESTORED_NOTE = "흐름도에는 다음 새벽 정리가 끝난 뒤부터 다시 나옵니다."
# 짝의 두 줄을 늘 같은 차례로: 어느 쪽 번호로 불러도 서로 기다리다 막히지 않게
LOCK_ROWS_SQL = "SELECT FROM knowledge_assertion WHERE assertion_id = ANY($1::uuid[]) ORDER BY assertion_id FOR UPDATE"


async def _relations(conn, keeper: Keeper, filters: Sql, tail: Sql = Sql("")) -> list[dict]:
    view = keeper.who.view
    sql, args = render(RELATIONS_SQL, is_current=Sql(_CURRENT), pair_row=pair_row_sql("ka"), mate_row=pair_row_sql("m"), visible=docs_sql(keeper.who), subject_open=view_sql(view, "s"), object_open=view_sql(view, "o"),
                       source_usable=derivable_sql("src"), subject_usable=derivable_sql("s"), object_usable=derivable_sql("o"), filters=Sql(" AND ") + filters, tail=tail)
    return [dict(row) for row in await conn.fetch(sql, *args)]


def _shown(row: dict) -> dict:
    def end(name: str) -> RelationEnd:
        restricted = row[f"{name}_restricted"]
        return RelationEnd(doc_id=row[f"{name}_key"], title=None if restricted else row[f"{name}_title"], restricted=restricted)
    return {**{key: row[key] for key in ("assertion_id", "relation_type", "source_doc_id", "source_type", "status", "is_active", "object_reference_code")},
            "clause": row["clause_ref"], "subject": end("subject"), "object": end("object")}


async def list_relations(keeper: Keeper, query: RelationListQuery) -> RelationListResponse:
    """지금 판의 관계만: 지난 판의 줄은 되살릴 수 없음."""
    filters = LISTED + (Sql(" AND ka.status = 'revoked'") if query.status == "revoked" else TURNED_ON)
    if query.doc_id is not None:
        filters += Sql(" AND $? IN (ka.subject_key, ka.object_key)", (query.doc_id,))
    if query.relation_type is not None:
        filters += Sql(" AND ka.relation_type = $?", (query.relation_type,))
    if key := page_key(query.cursor, query.page()):
        filters += Sql(" AND (ka.created_at, ka.assertion_id) < ($?, $?)", key)
    async with keeper.pool.acquire() as conn:
        rows = await _relations(conn, keeper, filters, Sql("ORDER BY ka.created_at DESC, ka.assertion_id DESC LIMIT $?", (query.limit + 1,)))
    page = rows[:query.limit]
    cursor = page_cursor(query.page(), page[-1]["created_at"], page[-1]["assertion_id"]) if len(rows) > query.limit else None
    return RelationListResponse(relations=[Relation(**_shown(row)) for row in page], next_cursor=cursor, trace_id=keeper.trace_id)


async def _locked(conn, keeper: Keeper, assertion_id: UUID) -> dict:
    """문서 → 관계 줄 차례로 잠그고 다시 읽음. 게시(문서를 잠그고 줄을 넣음)와 겹치면 한쪽이 기다림."""
    wanted = Sql("ka.assertion_id = $?", (assertion_id,))
    if rows := await _relations(conn, keeper, wanted):
        await lock_documents(conn, [rows[0][key] for key in ("source_doc_id", "subject_key", "object_key")])
        await conn.execute(LOCK_ROWS_SQL, _both(rows[0]))
        rows = await _relations(conn, keeper, wanted)
    if not rows:
        ends = Sql("SELECT unnest(ARRAY[ka.source_doc_id, ka.subject_key, ka.object_key]) FROM knowledge_assertion ka WHERE ka.assertion_id = $?", (assertion_id,))
        raise await keeper.refuse_unseen(conn, ends, ApiError(404, "NOT_FOUND", "관계를 찾을 수 없습니다."), docs_sql(keeper.who))
    return rows[0]


def _both(row: dict) -> list[UUID]:
    return [row["assertion_id"], *([row["mate_id"]] if row["mate_id"] else [])]


def _detail(row: dict, status: str, reason: str | None) -> dict:
    other = row["object_key"] if row["source_doc_id"] == row["subject_key"] else row["subject_key"]
    return {"target_type": "knowledge_assertion", "target_id": str(row["assertion_id"]), "relation_type": row["relation_type"], "doc_id": row["source_doc_id"],
            "other_doc_id": other, "before": {"status": row["status"]}, "after": {"status": status}, "reason": reason}


async def apply_revoke(conn, keeper: Keeper, assertion_id: UUID, reason: str) -> None:
    """부르는 쪽 트랜잭션 안의 거두기. 쌍이면 열린 "다시 확인"도 닫음."""
    row = await _locked(conn, keeper, assertion_id)
    if row["status"] == "revoked":
        raise _conflict("RELATION_REVOKED", "이미 거둔 관계입니다.")
    if not row["is_current"]:
        raise _conflict("RELATION_NOT_CURRENT", "지난 판의 관계입니다.")
    await conn.execute(_REVOKE_SQL, _both(row), keeper.ctx.user_id)
    if row["relation_type"] == CONFLICTS_WITH:
        await close_rechecks(conn, [str(key) for key in _both(row)], Decision("revoked", keeper.ctx.user_id))
    await keeper.record(conn, "review_revoke", _detail(row, "revoked", reason))


async def revoke_relation(keeper: Keeper, assertion_id: UUID, reason: str) -> RelationResponse:
    reason, warnings = keeper.checked(reason)
    async with keeper.writing() as conn:
        await apply_revoke(conn, keeper, assertion_id, reason)
        return await _response(conn, keeper, assertion_id, warnings)


async def restore_relation(keeper: Keeper, assertion_id: UUID, reason: str | None, *, graph_store: bool) -> RelationResponse:
    """거둔 것을 되돌림. 새 판에서도 거둔 채로 들어가므로, 이것이 없으면 잘못 누른 한 번이 영영 남음(원문 없음). `graph_store` 는 그래프 저장소(AGE)를 쓰는 서버인지."""
    reason, warnings = keeper.checked(reason)
    async with keeper.writing() as conn:
        row = await _locked(conn, keeper, assertion_id)
        if row["status"] != "revoked":
            raise _conflict("RELATION_NOT_REVOKED", "거둔 관계가 아닙니다.")
        if not row["is_current"]:
            raise _conflict("RELATION_NOT_CURRENT", "지난 판의 관계입니다.")
        if not row["usable"]:
            raise _conflict("SOURCE_UNAVAILABLE", "관계의 문서가 A급이거나 현행 판이 없습니다.")
        try:
            await conn.execute(_RESTORE_SQL, _both(row), keeper.ctx.user_id)
        except asyncpg.UniqueViolationError:
            raise _conflict("CONFLICT_EXISTS", "같은 두 문서의 충돌이 이미 새로 등록되어 있습니다.") from None
        await keeper.record(conn, "relation_update", {"op": "restore", **_detail(row, "approved", reason)})
        note = RESTORED_NOTE if graph_store and row["relation_type"] in IN_GRAPH else None
        return (await _response(conn, keeper, assertion_id, warnings)).model_copy(update={"note": note})


async def _response(conn, keeper: Keeper, assertion_id: UUID, warnings: list[str]) -> RelationResponse:
    [row] = await _relations(conn, keeper, Sql("ka.assertion_id = $?", (assertion_id,)))
    return RelationResponse(**_shown(row), warnings=warnings, trace_id=keeper.trace_id)
