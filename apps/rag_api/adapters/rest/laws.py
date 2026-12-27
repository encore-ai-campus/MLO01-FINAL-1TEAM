"""법령 조회 REST 서브 라우터(`/api/v1/laws`, 2경로). 승인된 직원이면 누구나, 감사 없음(공개 자료)."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from rag_api.adapters.rest.deps import _PRIVATE_NO_STORE, _PRIVATE_NO_STORE_HEADERS, require_trusted_active
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, trace_id
from rag_api.contracts.laws import LawDateQuery, LawId, LawResponse, LawSearchQuery, LawSearchResponse
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_api.laws import service
from rag_shared import rate_limits
from rag_shared.errors import error_responses
from rag_shared.policy_settings import request_policy

router = APIRouter()
Staff = Annotated[AuthContext, Depends(require_trusted_active)]
_403 = "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · ACCOUNT_INACTIVE: 막힌 계정"
_503 = "SERVICE_UNAVAILABLE: 요청자 정보 · 공용 호출 한도 또는 DB 를 확인하지 못함"


def _reader(request: Request, response: Response) -> service.LawReader:
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return service.LawReader(request.app.state.pool, request_policy(request, "law_sync").enabled,
                             request_policy(request, "answer_evidence").similarity_min, request_policy(request, "search_tuning").fusion.rrf_k,
                             trace_id(request))


Reader = Annotated[service.LawReader, Depends(_reader)]


@router.get("/laws", summary="조문 찾기",
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({401: None, 403: _403, 422: None, 429: None, 500: None, 503: _503})})
async def find_laws(request: Request, asked: Annotated[LawSearchQuery, Query()], ctx: Staff, reader: Reader) -> LawSearchResponse:
    """기준일에 시행 중인 법령의 조문. 질문을 임베딩하므로 호출 한도는 검색(`search`) 몫."""
    await rate_limits.enforce(request, ctx, "search", reader.trace_id)
    try:
        return await reader.find(request.app.state.engine, asked, ctx.active_pack)
    except IndexUnavailable as exc:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.") from exc


async def _document_limit(request: Request, ctx: Staff) -> None:
    await rate_limits.enforce(request, ctx, "document", trace_id(request))


@router.get("/laws/{law_id}", summary="조문 보기", dependencies=[Depends(_document_limit)],
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({401: None, 403: _403, 404: "NOT_FOUND: 없는 번호이거나 기준일에 시행 중인 판이 없음",
                                          422: None, 429: None, 500: None, 503: _503})})
async def get_law(law_id: LawId, asked: Annotated[LawDateQuery, Query()], reader: Reader) -> LawResponse:
    """기준일에 시행 중인 판의 조문 전부와, 갖고 있는 판 목록. 호출 한도는 원문 보기(`document`) 몫."""
    return await reader.view(law_id, asked.as_of_date)
