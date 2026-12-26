"""설정 · 신고 검수 관리 REST 서브 라우터(`/admin/v1/{feedback*,departments/*/ojt-questions,ojt/*,packs*}`, 9라우트)."""
from typing import Annotated
from uuid import UUID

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
    require_feedback_admin,
    require_review_manager,
    require_trusted_active,
)
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, trace_id
from rag_api.contracts.feedback_review import (
    FeedbackDetailResponse,
    FeedbackUpdateRequest,
    FeedbackUpdateResponse,
    GoldenExportQuery,
    GoldenExportResponse,
    ReviewListQuery,
    ReviewListResponse,
)
from rag_api.contracts.ojt import ManagedOjtQuestionsResponse, OjtQuestionsResponse, OjtQuestionsUpdateRequest
from rag_api.contracts.packs import PackListResponse, PackSwitchRequest, PackSwitchResponse
from rag_api.feedback import detail, export, process, review
from rag_api.settings import ojt, packs
from rag_api.settings.snapshot import request_departments
from rag_api.shared.csv_export import CsvResponse
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses
from rag_shared.policy import ADMIN
from rag_shared.policy.who import has_role
from rag_shared.policy_settings import DEFAULTS, request_policy, request_reader, view_policy
from rag_shared.policy_settings.input_pii_policy import pii_phrase

router = APIRouter()
_REVIEW_403 = "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · ROLE_REQUIRED: 검수 권한 필요"
_FEEDBACK_REVIEW_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · ACCOUNT_INACTIVE: 막힌 계정 · "
                        "ROLE_REQUIRED: 검수 권한 필요")
_DOC_MANAGER_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                    "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 부서 관리자 이상 권한 필요")
_FEEDBACK_404 = "NOT_FOUND: 없는 신고, PG 보관 분기 밖 신고 또는 검수 범위(주 부서 소관) 밖 신고"


async def require_pack_switch_reauth(ctx: DocAdmin) -> AuthContext:
    """서버 재인증 연동 전에는 관리자 직접 호출도 업무 팩 전환을 막음(WEB 과 같은 403). 관리자 확인 뒤 · 본문 검증 전."""
    raise ApiError(403, "REAUTH_REQUIRED", "서버 재인증 연동 후 업무 팩을 변경할 수 있습니다.")


@router.get("/feedback", summary="신고 검수 목록",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None, 403: _REVIEW_403, 422: None, 500: None, 503: None}),
            })
async def get_feedback_list(request: Request, response: Response, filters: Annotated[ReviewListQuery, Query()],
                            ctx: Annotated[AuthContext, Depends(require_review_manager)]) -> ReviewListResponse:
    scope = feedback_review_scope(request, ctx)  # 의존성과 같은 요청 고정 스냅샷
    result = await review.list_feedback(request.app.state.pool, filters, request_reader(request, ctx), trace_id(request), scope,
                                        view_policy(request).hide_answers_citing_levels)
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


async def _review_caller(request: Request, response: Response,
                         ctx: Annotated[AuthContext, Depends(require_review_manager)]) -> detail.Caller:
    """상세 · 처리 공용: 검수 권한 확인, 성공 응답의 캐시 금지, 요청 묶음."""
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return detail.Caller(request_reader(request, ctx), dict(request_departments(request) or {}), trace_id(request), client_ip(request),
                         feedback_review_scope(request, ctx), request_policy(request, "feedback_policy"),
                         pii_block(request), view_policy(request).hide_answers_citing_levels)  # 의존성과 같은 요청 고정 스냅샷


ReviewCaller = Annotated[detail.Caller, Depends(_review_caller)]


@router.get("/feedback/golden-candidates/export", summary="Golden QA 후보 내보내기", response_model=GoldenExportResponse,
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS, "content": {"text/csv": {"schema": {"type": "string"}}}},
                **error_responses({401: None, 403: _DOC_ADMIN_ONLY_403, 422: None, 500: None, 503: None}),
            })
async def export_golden_candidates(request: Request, response: Response, query: Annotated[GoldenExportQuery, Query()],
                                   ctx: Annotated[AuthContext, Depends(require_feedback_admin)]) -> Response:
    # 범위는 전사(신고 검수 설정과 따로, 계획 1.2), 등급 · 개인정보 종류는 요청 고정 스냅샷
    caller = detail.Caller(request_reader(request, ctx), {}, trace_id(request), client_ip(request), "all",
                           request_policy(request, "feedback_policy"), pii_block(request), view_policy(request).hide_answers_citing_levels)
    cases = await export.golden_cases(request.app.state.pool, caller, query)
    if query.format == "json":
        response.headers["Cache-Control"] = _PRIVATE_NO_STORE
        return GoldenExportResponse(cases=cases, trace_id=trace_id(request))
    result = CsvResponse(await export.write_cases(cases), export.csv_filename(query.start, query.end))
    result.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.get("/feedback/{feedback_id}", summary="신고 상세",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({401: None, 403: _FEEDBACK_REVIEW_403, 404: _FEEDBACK_404, 422: None, 500: None, 503: None}),
            })
async def get_feedback_detail(request: Request, feedback_id: UUID, caller: ReviewCaller) -> FeedbackDetailResponse:
    return await detail.get_feedback(request.app.state.pool, feedback_id, caller)


@router.patch("/feedback/{feedback_id}", summary="신고 처리 · Golden QA 후보 표시",
              responses={
                  200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                  **error_responses({
                      400: f"VALIDATION_FAILED: 처리 메모에 {pii_phrase(DEFAULTS['input_pii_policy'].block_types)}가 있음",
                      401: None, 403: _FEEDBACK_REVIEW_403, 404: _FEEDBACK_404,
                      409: "CONFLICT: detail.reason = LIKE_NOT_REVIEWABLE(좋아요 처리) · FEEDBACK_CLOSED(끝난 신고의 상태 · 메모) · "
                           "FEEDBACK_TRANSITION_INVALID(허용되지 않는 전이) · FEEDBACK_ANSWER_HIDDEN(볼 권한이 없어 답변이 가려진 신고를 끝냄) · GOLDEN_EVIDENCE_UNVERIFIED(근거를 확인할 수 없는 후보 표시)",
                      413: None, 422: None, 500: None,
                      503: "SERVICE_UNAVAILABLE: 일시 장애 또는 처리 상태 · 메모 수정 권한이 아직 서버 DB 에 없음",
                  }),
              })
async def patch_feedback(request: Request, feedback_id: UUID, body: FeedbackUpdateRequest,
                         caller: ReviewCaller) -> FeedbackUpdateResponse:
    return await process.update_feedback(request.app.state.pool, feedback_id, body, caller)


@router.get("/ojt/questions", summary="고칠 수 있는 OJT 추천 질문 조회",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({401: None, 403: _DOC_MANAGER_403, 500: None, 503: None}),
            })
async def get_managed_ojt_questions(request: Request, response: Response, ctx: DocManager) -> ManagedOjtQuestionsResponse:
    result = await ojt.managed_questions(request.app.state.pool, ctx, trace_id(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


def _ojt_edit(request: Request, ctx: AuthContext) -> ojt.OjtEdit:
    return ojt.OjtEdit(request.app, ctx, trace_id(request), client_ip(request), request_policy(request, "request_limits"))


@router.put("/departments/{dept_code}/ojt-questions", summary="부서 OJT 추천 질문 수정",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None,
                    403: _DOC_MANAGER_403,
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
    result = await ojt.update_department_questions(_ojt_edit(request, ctx), dept_code, body)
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
    result = await ojt.update_public_questions(_ojt_edit(request, ctx), body)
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
    if not has_role(ctx, (ADMIN,)):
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
                    403: _DOC_ADMIN_ONLY_403 + " · REAUTH_REQUIRED: 서버 재인증 연동 전 업무 팩 변경 차단",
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
