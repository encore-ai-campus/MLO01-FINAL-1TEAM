"""관계 종류의 목록 · 추가 · 수정(13차 63 · 81줄). 이름표만 정함: 더한 종류로 관계를 만드는 길은 아직 없음(답변과 화면에 어떻게 쓸지 정한 원문 없음)."""
import asyncpg

from rag_api.documents.admin.common import _conflict
from rag_api.knowledge.access import Keeper
from rag_api.knowledge.contracts import RelationType, RelationTypeCreateRequest, RelationTypeListResponse, RelationTypeResponse, RelationTypeUpdateRequest
from rag_api.knowledge.relations import LISTED, TURNED_ON
from rag_api.settings.ontology_admin import docs_sql
from rag_api.shared.column_update import changed
from rag_shared.errors import ApiError
from rag_shared.sql import Sql, render

# 코드와 DB 가 뜻을 정해 두고 쓰는 여섯(14차 60 ~ 67줄). DB CHECK `chk_ontology_relation_type_built_in` 도 막음
BUILT_IN = ("belongsTo", "responsibleFor", "precedes", "requiresForm", "conflictsWith", "references")
RELATION_TYPES_SQL = """
SELECT t.relation_type, t.description, t.is_symmetric, t.is_active, t.relation_type = ANY({built_in}::text[]) AS built_in,
       (SELECT count(*) FROM knowledge_assertion ka JOIN document src ON src.doc_id = ka.source_doc_id
        WHERE ka.relation_type = t.relation_type AND {listed}
          AND NOT EXISTS (SELECT FROM document d WHERE d.doc_id IN (ka.source_doc_id, ka.subject_key, ka.object_key) AND NOT {visible})) AS relations
FROM ontology_relation_type t WHERE {wanted}
ORDER BY built_in DESC, t.relation_type
"""
_INSERT_SQL = "INSERT INTO ontology_relation_type (relation_type, description, is_symmetric) VALUES ($1, $2, $3)"
_UPDATE_SQL = "UPDATE ontology_relation_type SET description = $2, is_symmetric = $3, is_active = $4 WHERE relation_type = $1"
_EDITED = ("description", "is_symmetric", "is_active")


async def _types(conn, keeper: Keeper, wanted: Sql = Sql("TRUE")) -> list[dict]:
    sql, args = render(RELATION_TYPES_SQL, built_in=list(BUILT_IN), listed=LISTED + TURNED_ON, visible=docs_sql(keeper.who), wanted=wanted)
    return [dict(row) for row in await conn.fetch(sql, *args)]


async def _response(conn, keeper: Keeper, name: str, warnings: list[str]) -> RelationTypeResponse:
    [row] = await _types(conn, keeper, Sql("t.relation_type = $?", (name,)))
    return RelationTypeResponse(**row, warnings=warnings, trace_id=keeper.trace_id)


async def list_types(keeper: Keeper) -> RelationTypeListResponse:
    async with keeper.pool.acquire() as conn:
        return RelationTypeListResponse(relation_types=[RelationType(**row) for row in await _types(conn, keeper)], trace_id=keeper.trace_id)


async def create_type(keeper: Keeper, body: RelationTypeCreateRequest) -> RelationTypeResponse:
    description, warnings = keeper.checked(body.description, "description")
    async with keeper.writing() as conn:
        try:
            await conn.execute(_INSERT_SQL, body.relation_type, description, body.is_symmetric)
        except asyncpg.UniqueViolationError:
            raise _conflict("TYPE_EXISTS", "이미 있는 관계 종류입니다.") from None
        after = {"description": description, "is_symmetric": body.is_symmetric, "is_active": True}
        await keeper.record(conn, "relation_type_update", {"relation_type": body.relation_type, "op": "create", "before": None, "after": after})
        return await _response(conn, keeper, body.relation_type, warnings)


async def _check_allowed(conn, name: str, changes: dict) -> None:
    if name in BUILT_IN and changes.keys() - {"description"}:
        raise _conflict("BUILT_IN_TYPE", "기본 관계 종류는 설명만 고칠 수 있습니다.")
    if "is_symmetric" in changes and await conn.fetchval("SELECT EXISTS (SELECT FROM knowledge_assertion WHERE relation_type = $1)", name):
        raise _conflict("TYPE_IN_USE", "관계가 있는 종류의 대칭은 바꿀 수 없습니다.")


async def update_type(keeper: Keeper, name: str, body: RelationTypeUpdateRequest) -> RelationTypeResponse:
    sent, warnings = body.model_dump(exclude_unset=True), []
    if "description" in sent:
        sent["description"], warnings = keeper.checked(sent["description"], "description")
    async with keeper.writing() as conn:
        current = await conn.fetchrow("SELECT description, is_symmetric, is_active FROM ontology_relation_type WHERE relation_type = $1 FOR UPDATE", name)
        if current is None:
            raise ApiError(404, "NOT_FOUND", "관계 종류를 찾을 수 없습니다.")
        if changes := changed(current, sent):
            await _check_allowed(conn, name, changes)
            await conn.execute(_UPDATE_SQL, name, *({**current, **changes}[column] for column in _EDITED))
            await keeper.record(conn, "relation_type_update", {"relation_type": name, "op": "update", "before": {column: current[column] for column in changes}, "after": changes})
        return await _response(conn, keeper, name, warnings)
