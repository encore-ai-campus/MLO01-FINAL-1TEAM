"""설정 · 신고 검수 관리 REST 서브 라우터(`/admin/v1/{feedback,departments/*/ojt-questions,ojt/*,packs*}`, 5경로)."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from rag_api.adapters.rest.deps import (
    DeptCodePath,
    DocAdmin,
    DocManager,
    _DOC_ADMIN_ONLY_403,
    _PRIVATE_NO_STORE,
    _PRIVATE_NO_STORE_HEADERS,
    _REASON_400,
    feedback_review_scope,
    pii_block,
    require_review_manager,
    require_trusted_active,
)
from rag_api.auth import pack_reauth
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, trace_id
from rag_api.contracts.feedback_review import ReviewListQuery, ReviewListResponse
from rag_api.contracts.ojt import OjtQuestionsResponse, OjtQuestionsUpdateRequest
from rag_api.contracts.packs import PackListResponse, PackSwitchRequest, PackSwitchResponse
from rag_api.feedback import review
from rag_api.settings import ojt, packs
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses

router = APIRouter()


@router.post("/packs/reauth", include_in_schema=False)
async def reauthenticate_pack(request: Request, response: Response, ctx: DocAdmin):
    return await pack_reauth.authorize(request, response, ctx.user_id)


async def require_pack_switch_reauth(request: Request, ctx: DocAdmin) -> AuthContext:
    await pack_reauth.consume(request, ctx.user_id)
    return ctx


@router.get("/feedback", summary="신고 검수 목록",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None, 403: "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · ROLE_REQUIRED: 검수 권한 필요",
                    422: None, 500: None, 503: None}),
            })
async def get_feedback_list(request: Request, response: Response, filters: Annotated[ReviewListQuery, Query()],
                            ctx: Annotated[AuthContext, Depends(require_review_manager)]) -> ReviewListResponse:
    scope = feedback_review_scope(request, ctx.role)  # 의존성과 같은 요청 고정 스냅샷
    result = await review.list_feedback(request.app.state.pool, filters, ctx, trace_id(request), scope)
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.put("/departments/{dept_code}/ojt-questions", summary="부서 OJT 추천 질문 수정",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None,
                    403: "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                         "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 부서 관리자 이상 권한 필요",
                    404: "NOT_FOUND: 없는 부서, 폐지 부서 또는 부서 관리자의 타 부서",
                    413: None, 422: None, 500: None, 503: None,
                }),
            })
async def put_department_ojt_questions(
    request: Request,
    response: Response,
    dept_code: DeptCodePath,
    body: OjtQuestionsUpdateRequest,
    ctx: DocManager,
) -> OjtQuestionsResponse:
    result = await ojt.update_department_questions(
        request.app.state.pool, dept_code, body, ctx, trace_id(request), app=request.app, ip=client_ip(request),
    )
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.put("/ojt/public-questions", summary="공개 OJT 추천 질문 수정",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None,
                    403: _DOC_ADMIN_ONLY_403,
                    413: None, 422: None, 500: None, 503: None,
                }),
            })
async def put_public_ojt_questions(
    request: Request,
    response: Response,
    body: OjtQuestionsUpdateRequest,
    ctx: DocAdmin,
) -> OjtQuestionsResponse:
    result = await ojt.update_public_questions(
        request.app.state.pool, body, ctx, trace_id(request), app=request.app, ip=client_ip(request),
    )
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.get("/packs", summary="업무 팩 조회",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None,
                    403: "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                         "ACCOUNT_INACTIVE: 중지된 계정 · ROLE_REQUIRED: 전사 관리자 권한 필요",
                    500: None, 503: None,
                }),
            })
async def get_packs(request: Request, response: Response,
                    ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> PackListResponse:
    if ctx.role != "ADMIN":
        raise ApiError(403, "ROLE_REQUIRED", "업무 팩 조회에는 전사 관리자 권한이 필요합니다.")
    result = await packs.get_packs(request.app, request.app.state.pool, trace_id(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.put("/packs/active", summary="활성 업무 팩 전환",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    400: _REASON_400,
                    401: None,
                    403: _DOC_ADMIN_ONLY_403 + " · REAUTH_REQUIRED: 관리자 재인증 필요",
                    409: "CONFLICT: 검증 게이트 미충족(강제 사유 필요 또는 강제 모드 차단) 또는 보안 위반(ACL 누수·법령 혼입)",
                    413: None, 422: None, 500: None, 503: None,
                }),
            })
async def put_active_pack(
    request: Request,
    response: Response,
    body: PackSwitchRequest,
    ctx: Annotated[AuthContext, Depends(require_pack_switch_reauth)],
) -> PackSwitchResponse:
    s = request.app.state
    result = await packs.switch_active_pack(
        request.app, s.pool, body, ctx, s.cfg, trace_id(request), ip=client_ip(request),
        pii_block=pii_block(request),
    )
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result
