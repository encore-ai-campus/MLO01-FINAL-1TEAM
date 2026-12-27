"""사전 후보 검수 REST 서브 라우터(`/admin/v1/ontology/candidates*`, 4경로 · 1.0 밖 · 정책 설정화 계획 2.1).

권한은 용어 사전 관리와 같은 `edit_dictionary`(`ConceptAdmin`).
"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from rag_api.adapters.rest.admin_ontology import _WRITE_503, ConceptAdmin, _edit, _no_store
from rag_api.adapters.rest.deps import _FEATURE_403, _PRIVATE_NO_STORE_HEADERS, _REASON_400
from rag_api.contracts.common import trace_id
from rag_api.contracts.ontology_candidates import (
    CandidateApproveRequest,
    CandidateApproveResponse,
    CandidateListQuery,
    CandidateListResponse,
    CandidateRejectRequest,
    CandidateResponse,
)
from rag_api.settings import ontology_candidates
from rag_shared.errors import error_responses
from rag_shared.policy_settings import request_reader

router = APIRouter(dependencies=[Depends(_no_store)])
CANDIDATES = "/ontology/candidates"
_404 = "NOT_FOUND: 없는 후보(출처나 개념을 볼 수 없는 후보 포함)"
_READ = {401: None, 403: _FEATURE_403, 422: None, 500: None, 503: None}


def _decide_errors(conflict: str, unavailable: str | None) -> dict:
    return {
        200: {"headers": _PRIVATE_NO_STORE_HEADERS},
        **error_responses({400: _REASON_400, **_READ, 404: _404, 409: conflict, 413: None, 503: unavailable}),
    }


@router.get(CANDIDATES, summary="사전 후보 목록",
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS}, **error_responses(_READ)})
async def admin_list_candidates(request: Request, query: Annotated[CandidateListQuery, Query()],
                                ctx: ConceptAdmin) -> CandidateListResponse:
    return await ontology_candidates.list_candidates(request.app.state.pool, query, request_reader(request, ctx), trace_id(request))


@router.get(CANDIDATES + "/{task_id}", summary="사전 후보 상세",
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS}, **error_responses({**_READ, 404: _404})})
async def admin_get_candidate(request: Request, task_id: UUID, ctx: ConceptAdmin) -> CandidateResponse:
    return await ontology_candidates.get_candidate(request.app.state.pool, task_id, request_reader(request, ctx), trace_id(request))


@router.post(CANDIDATES + "/{task_id}/approve", summary="사전 후보 승인",
             responses=_decide_errors("CONFLICT: 이미 결정함(CANDIDATE_DECIDED) · 요청 뒤 개념이 바뀜(CONCEPT_CHANGED) · "
                                      "출처가 A급이거나 현행 판 없음(SOURCE_UNAVAILABLE) · 뽑은 뒤 출처를 보는 사람이 달라짐(SOURCE_ACCESS_CHANGED) · 내용이 사전 형식에 맞지 않음"
                                      "(CANDIDATE_INVALID) · 같은 ID(CONCEPT_EXISTS) · 표기 충돌(TERM_CONFLICT) · "
                                      "회수한 개념(CONCEPT_REVOKED)", _WRITE_503))
async def admin_approve_candidate(request: Request, task_id: UUID, ctx: ConceptAdmin,
                                  body: CandidateApproveRequest | None = None) -> CandidateApproveResponse:
    return await ontology_candidates.approve_candidate(_edit(request, ctx), task_id, body or CandidateApproveRequest())


@router.post(CANDIDATES + "/{task_id}/reject", summary="사전 후보 반려",
             responses=_decide_errors("CONFLICT: 이미 결정함(CANDIDATE_DECIDED)", None))
async def admin_reject_candidate(request: Request, task_id: UUID, body: CandidateRejectRequest,
                                 ctx: ConceptAdmin) -> CandidateResponse:
    return await ontology_candidates.reject_candidate(_edit(request, ctx), task_id, body)
