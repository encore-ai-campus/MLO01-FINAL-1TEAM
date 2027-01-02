"""지식 관계(`/admin/v1/ontology/relations*`, 일 `edit_dictionary`)와 규정 충돌 쌍(`/admin/v1/conflicts*`, 일 `review_knowledge`)의 REST 서브 라우터."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from rag_api.adapters.rest.admin_ontology import _no_store
from rag_api.adapters.rest.deps import _FEATURE_403, _PRIVATE_NO_STORE_HEADERS, _REASON_400, pii_policy, request_features, require_feature
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import PgText, trace_id
from rag_api.contracts.conflict_candidates import CandidateDecisionResponse, ConflictCandidateListResponse, ConflictCandidateResponse
from rag_api.knowledge import candidates, pairs, relation_types, relations
from rag_api.knowledge.access import Keeper
from rag_api.knowledge.contracts import (CandidateApproveRequest, CandidateListQuery, ConflictCreateRequest, ConflictListQuery, ConflictListResponse, ConflictResponse, ConflictUpdateRequest, NoteRequest,
                                         ReasonRequest, RelationListQuery, RelationListResponse, RelationResponse, RelationTypeCreateRequest, RelationTypeListResponse, RelationTypeResponse,
                                         RelationTypeUpdateRequest, RestoreRequest)
from rag_api.contracts.unregistered_terms import UnregisteredTermsQuery, UnregisteredTermsResponse
from rag_api.settings.display import request_display
from rag_api.settings.unregistered_terms import list_terms
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses
from rag_shared.policy.features import Feature
from rag_shared.policy_settings import request_reader

router = APIRouter(dependencies=[Depends(_no_store)])
RELATIONS, RELATION_TYPES, CONFLICTS = "/ontology/relations", "/ontology/relation-types", "/conflicts"
UNREGISTERED_TERMS = "/ontology/unregistered-terms"
CANDIDATES = CONFLICTS + "/candidates"
_WRITE_503 = "SERVICE_UNAVAILABLE: DB 장애, 또는 관계를 고치는 권한이 아직 서버 DB 에 없음"
_READ = {401: None, 403: _FEATURE_403, 422: None, 500: None, 503: None}
_PAIR_403 = _FEATURE_403 + " · 두 문서의 소관을 모두 맡지 않은 사람이 우선순위를 정함"
_PAIR_404 = "NOT_FOUND: 없는 쌍(볼 수 없거나 A급인 문서가 든 쌍, 맡지 않은 쌍 포함)"
_CANDIDATE_404 = "NOT_FOUND: 없는 후보(볼 수 없거나 A급이거나 지난 판이 된 문서가 든 후보, 맡지 않은 후보 포함)"
_KEPT_409 = "CONFLICT: 거둔 쌍(CONFLICT_REVOKED) · 바뀐 것도 열린 다시 확인도 없어 적은 글을 남길 자리가 없음(NO_OPEN_RECHECK)"
_RELATION_404 = "NOT_FOUND: 없는 관계(볼 수 없는 문서의 관계 포함)"


def keeper_of(request: Request, ctx: AuthContext, feature: Feature) -> Keeper:
    """그 일을 하는 사람과 맡은 부서, 이 요청에 고정한 설정."""
    return Keeper(request.app.state.pool, request_reader(request, ctx), trace_id(request), client_ip(request), pii_policy(request),
                  request_display(request).conflict_policy, request_features(request, ctx).depts(feature))


def keeper_for(feature: Feature):
    async def dependency(request: Request, ctx: Annotated[AuthContext, Depends(require_feature(feature))]) -> Keeper:
        return keeper_of(request, ctx, feature)
    return dependency


RelationKeeper = Annotated[Keeper, Depends(keeper_for("edit_dictionary"))]
PairKeeper = Annotated[Keeper, Depends(keeper_for("review_knowledge"))]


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
async def admin_restore_relation(request: Request, assertion_id: UUID, keeper: RelationKeeper, body: RestoreRequest | None = None) -> RelationResponse:
    return await relations.restore_relation(keeper, assertion_id, body.reason if body else None, graph_store=request.app.state.cfg.graph_backend == "age")


@router.get(RELATION_TYPES, summary="관계 종류 목록", responses=_reads())
async def admin_list_relation_types(keeper: RelationKeeper) -> RelationTypeListResponse:
    return await relation_types.list_types(keeper)


@router.post(RELATION_TYPES, summary="관계 종류 추가", status_code=201, responses=_writes("CONFLICT: 이미 있는 종류(TYPE_EXISTS)", None, ok=201))
async def admin_create_relation_type(body: RelationTypeCreateRequest, keeper: RelationKeeper) -> RelationTypeResponse:
    return await relation_types.create_type(keeper, body)


@router.patch(RELATION_TYPES + "/{relation_type}", summary="관계 종류 수정",
              responses=_writes("CONFLICT: 기본 종류는 설명만 고침(BUILT_IN_TYPE) · 관계가 있는 종류의 대칭은 못 바꿈(TYPE_IN_USE)", "NOT_FOUND: 없는 종류"))
async def admin_update_relation_type(relation_type: PgText, body: RelationTypeUpdateRequest, keeper: RelationKeeper) -> RelationTypeResponse:
    return await relation_types.update_type(keeper, relation_type, body)


@router.get(UNREGISTERED_TERMS, summary="문서에 적혔는데 사전에 없는 용어", responses=_reads())
async def admin_list_unregistered_terms(query: Annotated[UnregisteredTermsQuery, Query()], keeper: RelationKeeper) -> UnregisteredTermsResponse:
    return await list_terms(keeper.pool, keeper.who, query.limit, keeper.trace_id)


@router.get(CONFLICTS, summary="규정 충돌 쌍 목록", responses=_reads())
async def admin_list_conflicts(query: Annotated[ConflictListQuery, Query()], keeper: PairKeeper) -> ConflictListResponse:
    return await pairs.list_conflicts(keeper, query)


@router.get(CANDIDATES, summary="올릴 때 찾은 충돌 후보 목록", responses=_reads())
async def admin_list_conflict_candidates(query: Annotated[CandidateListQuery, Query()], keeper: PairKeeper) -> ConflictCandidateListResponse:
    return await candidates.list_candidates(keeper, query)


@router.get(CANDIDATES + "/{task_id}", summary="충돌 후보의 두 조항", responses=_reads() | error_responses({404: _CANDIDATE_404}))
async def admin_get_conflict_candidate(task_id: UUID, keeper: PairKeeper) -> ConflictCandidateResponse:
    return await candidates.get_candidate(keeper, task_id)


@router.post(CANDIDATES + "/{task_id}/approve", summary="충돌 맞음: 쌍으로 등록",
             responses=_writes("CONFLICT: 이미 답함(CANDIDATE_DECIDED) · 올린 판이 아직 검수 대기(NOT_PUBLISHED) · 이미 등록한 쌍(CONFLICT_EXISTS)", _CANDIDATE_404, forbidden=_PAIR_403))
async def admin_approve_conflict_candidate(task_id: UUID, keeper: PairKeeper, body: CandidateApproveRequest | None = None) -> ConflictResponse:
    return await candidates.approve_candidate(keeper, task_id, body or CandidateApproveRequest())


@router.post(CANDIDATES + "/{task_id}/reject", summary="충돌 아님", responses=_writes("CONFLICT: 이미 답함(CANDIDATE_DECIDED)", _CANDIDATE_404))
async def admin_reject_conflict_candidate(task_id: UUID, keeper: PairKeeper, body: NoteRequest | None = None) -> CandidateDecisionResponse:
    return await candidates.reject_candidate(keeper, task_id, body.note if body else None)


@router.post(CONFLICTS, summary="규정 충돌 쌍 등록", status_code=201, responses=_writes("CONFLICT: 이미 등록한 쌍(CONFLICT_EXISTS)", None, ok=201, forbidden=_PAIR_403))
async def admin_create_conflict(body: ConflictCreateRequest, keeper: PairKeeper) -> ConflictResponse:
    return await pairs.create_conflict(keeper, body)


@router.patch(CONFLICTS + "/{conflict_id}", summary="규정 충돌 쌍의 조항 · 우선순위 고치기",
              responses=_writes(_KEPT_409, _PAIR_404, forbidden=_PAIR_403))
async def admin_update_conflict(conflict_id: UUID, body: ConflictUpdateRequest, keeper: PairKeeper) -> ConflictResponse:
    return await pairs.update_conflict(keeper, conflict_id, body)


@router.post(CONFLICTS + "/{conflict_id}/confirm", summary="규정 충돌 쌍이 아직 맞음", responses=_writes(_KEPT_409, _PAIR_404))
async def admin_confirm_conflict(conflict_id: UUID, keeper: PairKeeper, body: NoteRequest | None = None) -> ConflictResponse:
    return await pairs.confirm_conflict(keeper, conflict_id, body.note if body else None)


@router.post(CONFLICTS + "/{conflict_id}/revoke", summary="규정 충돌 쌍 거두기",
             responses=_writes("CONFLICT: 거둔 쌍(CONFLICT_REVOKED)", _PAIR_404))
async def admin_revoke_conflict(conflict_id: UUID, body: ReasonRequest, keeper: PairKeeper) -> ConflictResponse:
    return await pairs.revoke_conflict(keeper, conflict_id, body.reason)
