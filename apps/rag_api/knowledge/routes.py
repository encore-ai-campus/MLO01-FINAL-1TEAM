"""지식 관계(`/admin/v1/ontology/relations*`, 일 `edit_dictionary`)의 REST 서브 라우터."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from rag_api.adapters.rest.admin_ontology import _no_store
from rag_api.adapters.rest.deps import _FEATURE_403, _PRIVATE_NO_STORE_HEADERS, _REASON_400, pii_block, request_features, require_feature
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import trace_id
from rag_api.knowledge import relations
from rag_api.knowledge.access import Keeper
from rag_api.knowledge.contracts import ReasonRequest, RelationListQuery, RelationListResponse, RelationResponse, RestoreRequest
from rag_api.settings.display import request_display
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses
from rag_shared.policy.features import Feature
from rag_shared.policy_settings import request_reader

router = APIRouter(dependencies=[Depends(_no_store)])
RELATIONS = "/ontology/relations"
_WRITE_503 = "SERVICE_UNAVAILABLE: DB 장애, 또는 관계를 고치는 권한이 아직 서버 DB 에 없음"
_READ = {401: None, 403: _FEATURE_403, 422: None, 500: None, 503: None}
_RELATION_404 = "NOT_FOUND: 없는 관계(볼 수 없는 문서의 관계 포함)"


def keeper_for(feature: Feature):
    """그 일을 하는 사람과 맡은 부서, 이 요청에 고정한 설정."""
    async def dependency(request: Request, ctx: Annotated[AuthContext, Depends(require_feature(feature))]) -> Keeper:
        return Keeper(request.app.state.pool, request_reader(request, ctx), trace_id(request), client_ip(request), pii_block(request),
                      request_display(request).conflict_policy, request_features(request, ctx).depts(feature))
    return dependency


RelationKeeper = Annotated[Keeper, Depends(keeper_for("edit_dictionary"))]


def _reads(**more) -> dict:
    return {200: {"headers": _PRIVATE_NO_STORE_HEADERS}, **error_responses(_READ | more)}


def _writes(conflict: str, missing: str | None, *, ok: int = 200, forbidden: str = _FEATURE_403) -> dict:
    return {ok: {"headers": _PRIVATE_NO_STORE_HEADERS}, **error_responses({
        **_READ, 400: _REASON_400, 403: forbidden, **({404: missing} if missing else {}), 409: conflict, 413: None, 503: _WRITE_503})}


@router.get(RELATIONS, summary="지식 관계 목록", responses=_reads())
async def admin_list_relations(query: Annotated[RelationListQuery, Query()], keeper: RelationKeeper) -> RelationListResponse:
    return await relations.list_relations(keeper, query)


@router.post(RELATIONS + "/{assertion_id}/revoke", summary="지식 관계 거두기",
             responses=_writes("CONFLICT: 이미 거둠(RELATION_REVOKED) · 지난 판의 관계(RELATION_NOT_CURRENT)", _RELATION_404))
async def admin_revoke_relation(assertion_id: UUID, body: ReasonRequest, keeper: RelationKeeper) -> RelationResponse:
    return await relations.revoke_relation(keeper, assertion_id, body.reason)


@router.post(RELATIONS + "/{assertion_id}/restore", summary="거둔 관계 되살리기",
             responses=_writes("CONFLICT: 거둔 관계가 아님(RELATION_NOT_REVOKED) · 지난 판의 관계(RELATION_NOT_CURRENT) · 문서가 A급이거나 현행 판 없음(SOURCE_UNAVAILABLE)"
                               " · 같은 충돌 쌍이 새로 등록됨(CONFLICT_EXISTS)", _RELATION_404))
async def admin_restore_relation(assertion_id: UUID, keeper: RelationKeeper, body: RestoreRequest | None = None) -> RelationResponse:
    return await relations.restore_relation(keeper, assertion_id, body.reason if body else None)
