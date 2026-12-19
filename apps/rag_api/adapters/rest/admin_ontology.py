"""용어 사전 관리 REST 서브 라우터(`/admin/v1/ontology/concepts*`, 4경로 · ontology_concepts.md 3절)."""
from typing import Annotated

from fastapi import APIRouter, Path, Query, Request, Response

from rag_api.adapters.rest.deps import DocAdmin, _DOC_ADMIN_ONLY_403, _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS
from rag_api.contracts.common import PgText, trace_id
from rag_api.contracts.documents_admin import ReasonValidationError
from rag_api.contracts.ontology import (
    ConceptCreateRequest,
    ConceptListQuery,
    ConceptListResponse,
    ConceptResponse,
    ConceptRevokeRequest,
    ConceptUpdateRequest,
)
from rag_api.settings import ontology_admin
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses

router = APIRouter()
CONCEPTS = "/ontology/concepts"
ConceptIdPath = Annotated[PgText, Path(min_length=1, max_length=64)]
_PII_400 = ("VALIDATION_FAILED: 설명 · 회수 사유에 주민·외국인등록·여권·운전면허·카드·계좌번호가 있음(error.field)",
            ReasonValidationError)
_WRITE_503 = "SERVICE_UNAVAILABLE: DB 장애, 또는 용어 사전 내용 열의 수정 권한이 아직 서버 DB 에 없음"


def _write_errors(conflict: str, *, ok: int = 200, not_found: bool = True) -> dict:
    return {
        ok: {"headers": _PRIVATE_NO_STORE_HEADERS},
        **error_responses({
            400: _PII_400, 401: None, 403: _DOC_ADMIN_ONLY_403,
            **({404: "NOT_FOUND: 없는 개념(볼 수 없는 A급 문서에서 나온 개념 포함)"} if not_found else {}),
            409: conflict, 413: None, 422: "VALIDATION_FAILED: 입력 검사(error.field) 또는 고칠 수 없는 필드",
            500: None, 503: _WRITE_503,
        }),
    }


def _edit(request: Request, ctx) -> ontology_admin.Edit:
    return ontology_admin.Edit(request.app.state.pool, ctx, trace_id(request), client_ip(request))


@router.get(CONCEPTS, summary="용어 사전 목록",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({401: None, 403: _DOC_ADMIN_ONLY_403, 422: None, 500: None, 503: None}),
            })
async def admin_list_concepts(request: Request, response: Response, query: Annotated[ConceptListQuery, Query()],
                              ctx: DocAdmin) -> ConceptListResponse:
    result = await ontology_admin.list_concepts(request.app.state.pool, query, ctx, trace_id(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post(CONCEPTS, summary="용어 사전 개념 추가", status_code=201,
             responses=_write_errors("CONFLICT: 같은 개념 ID(CONCEPT_EXISTS) 또는 같은 열람 범위의 표기 충돌(TERM_CONFLICT)",
                                     ok=201, not_found=False))
async def admin_create_concept(request: Request, response: Response, body: ConceptCreateRequest,
                               ctx: DocAdmin) -> ConceptResponse:
    result = await ontology_admin.create_concept(_edit(request, ctx), body)
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.patch(CONCEPTS + "/{concept_id}", summary="용어 사전 개념 수정",
              responses=_write_errors("CONFLICT: 표기 충돌(TERM_CONFLICT) 또는 회수한 개념(CONCEPT_REVOKED)"))
async def admin_update_concept(request: Request, response: Response, concept_id: ConceptIdPath,
                               body: ConceptUpdateRequest, ctx: DocAdmin) -> ConceptResponse:
    result = await ontology_admin.update_concept(_edit(request, ctx), concept_id, body)
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post(CONCEPTS + "/{concept_id}/revoke", summary="용어 사전 개념 회수",
             responses=_write_errors("CONFLICT: 이미 회수한 개념(CONCEPT_REVOKED)"))
async def admin_revoke_concept(request: Request, response: Response, concept_id: ConceptIdPath, ctx: DocAdmin,
                               body: ConceptRevokeRequest | None = None) -> ConceptResponse:
    result = await ontology_admin.revoke_concept(_edit(request, ctx), concept_id, body or ConceptRevokeRequest())
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result
