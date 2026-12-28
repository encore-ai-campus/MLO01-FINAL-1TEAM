"""사전 변경 요청 REST 서브 라우터(`/admin/v1/ontology/requests*`, 3경로 · 1.0 밖 · 정책 설정화 계획 2.2).

켜기 `ontology_policy.change_requests.enabled`(끄면 세 경로 404, 등록은 그대로라 OpenAPI 같음) · 역할
`ontology_policy.change_requests.roles` 는 요청에 고정한 스냅샷 값.
"""
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Request

from rag_api.adapters.rest.admin_ontology import _edit, _no_store
from rag_api.adapters.rest.deps import _PRIVATE_NO_STORE_HEADERS, _REASON_400, require_trusted_active
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import trace_id
from rag_api.contracts.ontology import LIMITS_READY
from rag_api.contracts.ontology_candidates import CANDIDATE_LIMIT_DEFAULT, CandidateResponse
from rag_api.ontology_requests import service
from rag_api.ontology_requests.contracts import ChangeRequest, MineQuery, MineResponse, RequestableConceptList
from rag_shared.errors import ApiError, error_responses
from rag_shared.policy_settings import request_policy


async def require_enabled(request: Request) -> None:
    """끈 기능은 경로가 없는 것처럼 404(인증보다 먼저)."""
    if not request_policy(request, "ontology_policy").change_requests.enabled:
        raise ApiError(404, "NOT_FOUND", "사전 변경 요청을 받지 않습니다.")


async def require_requester(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    if ctx.role not in request_policy(request, "ontology_policy").change_requests.roles:
        raise ApiError(403, "ROLE_REQUIRED", "사전 변경 요청 권한이 필요합니다.")
    if not isinstance(ctx.dept_code, str) or not ctx.dept_code.strip():
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")
    if not LIMITS_READY or CANDIDATE_LIMIT_DEFAULT is None:  # 옛 배포 YAML(사전 · 후보 페이지 상한 키 없음)
        raise ApiError(503, "SERVICE_UNAVAILABLE", "용어 사전의 요청 한도 설정을 확인하지 못했습니다.")
    return ctx


Requester = Annotated[AuthContext, Depends(require_requester)]
router = APIRouter(dependencies=[Depends(require_enabled), Depends(_no_store)])
REQUESTS = "/ontology/requests"
_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · ACCOUNT_INACTIVE: 막힌 계정 · "
        "ROLE_REQUIRED: 사전 변경 요청 권한 필요")
_READ = {401: None, 403: _403, 404: "NOT_FOUND: 사전 변경 요청을 끔", 422: None, 500: None, 503: None}


@router.post(REQUESTS, summary="사전 변경 요청 제출", status_code=201,
             responses={201: {"headers": _PRIVATE_NO_STORE_HEADERS}, **error_responses({
                 **_READ, 400: _REASON_400, 413: None,
                 404: "NOT_FOUND: 사전 변경 요청을 끔 또는 요청할 수 없는 개념(다른 부서 B · 볼 수 없는 A급 출처 · 회수)",
                 409: "CONFLICT: 같은 대상의 처리 대기 요청이 있음(REQUEST_PENDING)"})})
async def submit_change_request(request: Request, body: Annotated[ChangeRequest, Body()], ctx: Requester) -> CandidateResponse:
    return await service.submit(_edit(request, ctx), body)


@router.get(REQUESTS + "/mine", summary="내 사전 변경 요청",
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS}, **error_responses(_READ)})
async def my_change_requests(request: Request, query: Annotated[MineQuery, Query()], ctx: Requester) -> MineResponse:
    return await service.mine(request.app.state.pool, query, ctx, trace_id(request))


@router.get(REQUESTS + "/concepts", summary="변경 요청할 수 있는 개념",
            responses={200: {"headers": _PRIVATE_NO_STORE_HEADERS}, **error_responses(_READ)})
async def requestable_concepts(request: Request, ctx: Requester) -> RequestableConceptList:
    return await service.concepts(request.app.state.pool, ctx, trace_id(request))
