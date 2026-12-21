"""REST 라우트(약속서 03A·03B·03D): 문서 검색·AI 답변·원문 보기. 판정·데이터 접근은 기능 모듈이 함(adapters.md).
요청자 정보는 `context.get_auth_context`(기본 비로그인)로 받고, 인증 모듈이 그 함수를 바꿔 끼웁니다(인증 경계 2절)."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from rag_api.adapters.qa import run_qa
from rag_api.adapters.search import run_search
from rag_api.auth import context
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, PgText, trace_id
from rag_api.contracts.documents import AclDenied, DocumentResponse
from rag_api.contracts.documents_admin import (
    AclRollbackRequest,
    AclUpdateRequest,
    AdminDocumentAclResponse,
    AdminDocumentDetailResponse,
    AdminDocumentListResponse,
    AdminDocumentResponse,
    DiscoverableRequest,
    DocumentListQuery,
    ExtendRequest,
    OptionalReasonRequest,
    ReactivateVersionRequest,
    ReasonValidationError,
    RejectVersionRequest,
    RestoreJobAcceptedResponse,
    RestoreJobStatusResponse,
    RollbackVersionRequest,
    UnpublishRequest,
    VersionDiffResponse,
)
from rag_api.contracts.feedback import ANSWER_MAX, FeedbackAccepted, FeedbackRequest, FeedbackValidationError
from rag_api.contracts.feedback_review import REVIEW_LIMIT_DEFAULT, ReviewListQuery, ReviewListResponse
from rag_api.contracts.ojt import OjtQuestionsResponse, OjtQuestionsUpdateRequest
from rag_api.contracts.packs import PackListResponse, PackSwitchRequest, PackSwitchResponse
from rag_api.contracts.qa import QARequest, QAResponse
from rag_api.contracts.search import ARCHIVE_LIMIT_DEFAULT, ArchiveSearchRequest, ArchiveSearchResponse, SearchRequest, SearchResponse
from rag_api.documents import admin as documents_admin, service as documents
from rag_api.feedback import review, service as feedback
from rag_api.settings import ojt, packs
from rag_api.settings.snapshot import request_departments
from rag_shared.auth_context import pin_settings_snapshot, pinned_active_pack
from rag_shared.limit_settings import request_limit
from rag_shared.rate_limits import enforce, user_profile
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses

router = APIRouter(prefix="/api/v1")
admin_router = APIRouter(prefix="/admin/v1")
Ctx = Annotated[AuthContext, Depends(context.get_auth_context)]
Active = Annotated[AuthContext, Depends(context.require_active)]  # 승인된 계정만. 본문 검증보다 먼저 401·403
_PRIVATE_NO_STORE = "private, no-store"
_PRIVATE_NO_STORE_HEADERS = {"Cache-Control": {"schema": {"type": "string", "const": _PRIVATE_NO_STORE}}}
_DOC_ADMIN_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                  "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 문서 관리 권한 필요")
_DOC_ADMIN_ONLY_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                       "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 전사 관리자 권한 필요")
_REASON_400 = ("VALIDATION_FAILED: 사유에 주민·외국인등록·여권·운전면허·카드·계좌번호가 있음", ReasonValidationError)
DocIdPath = Annotated[PgText, Path(min_length=1, max_length=request_limit("doc_id_max_chars"))]
DeptCodePath = Annotated[PgText, Path(min_length=1, max_length=32)]


async def require_trusted_active(ctx: Ctx) -> AuthContext:
    if isinstance(ctx, AuthContext):
        if ctx.principal_type in ("anonymous", "system"):
            raise context.unauthenticated()
        if (ctx.principal_type == "user" and isinstance(ctx.status, str)
                and (ctx.status != "ACTIVE" or isinstance(ctx.role, str)) and user_profile(ctx) is not None):
            return await context.require_active(ctx)
    raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 계정 정보를 확인하지 못했습니다.")


async def require_archive_user(ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    if ARCHIVE_LIMIT_DEFAULT is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "이전 자료 검색의 요청 한도 설정을 확인하지 못했습니다.")
    return ctx


def _check_feedback_pack(request: Request, ctx: AuthContext) -> None:
    pack = getattr(ctx, "active_pack", None)
    if not isinstance(pack, str) or not pack.strip() or pack != pinned_active_pack(request):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 활성 팩을 확인하지 못했습니다.")


async def require_feedback_user(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    _check_feedback_pack(request, ctx)
    if ANSWER_MAX is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "신고 접수의 요청 한도 설정을 확인하지 못했습니다.")
    return ctx


async def require_review_manager(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    if ctx.role not in ("ADMIN", "DEPT_MANAGER"):
        raise ApiError(403, "ROLE_REQUIRED", "신고 검수 권한이 필요합니다.")
    if ctx.role == "DEPT_MANAGER" and (not isinstance(ctx.dept_code, str) or not ctx.dept_code.strip()):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")
    _check_feedback_pack(request, ctx)
    if REVIEW_LIMIT_DEFAULT is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "신고 검수 목록의 요청 한도 설정을 확인하지 못했습니다.")
    return ctx


async def require_doc_manager(ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    if ctx.role not in ("ADMIN", "DEPT_MANAGER"):
        raise ApiError(403, "ROLE_REQUIRED", "문서 관리 권한이 필요합니다.")
    if ctx.role == "DEPT_MANAGER" and (not isinstance(ctx.dept_code, str) or not ctx.dept_code.strip()):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")
    return ctx


async def require_doc_admin(ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    if ctx.role != "ADMIN":
        raise ApiError(403, "ROLE_REQUIRED", "전사 관리자 권한이 필요합니다.")
    return ctx


DocManager = Annotated[AuthContext, Depends(require_doc_manager)]
DocAdmin = Annotated[AuthContext, Depends(require_doc_admin)]


async def require_pack_switch_reauth(ctx: DocAdmin) -> AuthContext:
    """서버 재인증 연동 전에는 관리자 직접 호출도 업무 팩 전환을 막음(WEB 과 같은 403). 관리자 확인 뒤 · 본문 검증 전."""
    raise ApiError(403, "REAUTH_REQUIRED", "서버 재인증 연동 후 업무 팩을 변경할 수 있습니다.")


@admin_router.get("/feedback", summary="신고 검수 목록",
                  responses={
                      200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                      **error_responses({
                          401: None, 403: "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · ROLE_REQUIRED: 검수 권한 필요",
                          422: None, 500: None, 503: None}),
                  })
async def get_feedback_list(request: Request, response: Response, filters: Annotated[ReviewListQuery, Query()],
                            ctx: Annotated[AuthContext, Depends(require_review_manager)]) -> ReviewListResponse:
    result = await review.list_feedback(request.app.state.pool, filters, ctx, trace_id(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.put("/departments/{dept_code}/ojt-questions", summary="부서 OJT 추천 질문 수정",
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
        request.app.state.pool, dept_code, body, ctx, trace_id(request), app=request.app,
    )
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.put("/ojt/public-questions", summary="공개 OJT 추천 질문 수정",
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
        request.app.state.pool, body, ctx, trace_id(request), app=request.app,
    )
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.get("/packs", summary="업무 팩 조회",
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


@admin_router.put("/packs/active", summary="활성 업무 팩 전환",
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
    )
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.get("/documents", summary="문서 관리 목록",
                  responses={
                      200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                      **error_responses({401: None, 403: _DOC_ADMIN_403, 422: None, 500: None, 503: None}),
                  })
async def admin_list_documents(request: Request, response: Response, filters: Annotated[DocumentListQuery, Query()],
                               ctx: DocManager) -> AdminDocumentListResponse:
    s = request.app.state
    result = await documents_admin.list_documents(s.pool, filters, ctx, s.cfg, trace_id(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.get("/documents/restore-jobs/{job_id}", summary="복원 작업 결과 조회",
                  responses={
                      200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                      **error_responses({
                          401: None, 403: _DOC_ADMIN_403,
                          404: "NOT_FOUND: 없는 복원 작업 또는 부서 관리자의 소관 밖 문서 작업",
                          422: None, 500: None, 503: None,
                      }),
                  })
async def admin_get_restore_job(request: Request, response: Response, job_id: UUID,
                                ctx: DocManager) -> RestoreJobStatusResponse:
    result = await documents_admin.get_restore_job(request.app.state.pool, job_id, ctx, trace_id(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.get("/documents/{doc_id}", summary="문서 관리 상세",
                  responses={
                      200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                      **error_responses({
                          401: None, 403: _DOC_ADMIN_403,
                          404: "NOT_FOUND: 없는 문서 또는 부서 관리자의 소관 밖 문서",
                          422: None, 500: None, 503: None,
                      }),
                  })
async def admin_get_document(request: Request, response: Response, doc_id: DocIdPath,
                             ctx: DocManager) -> AdminDocumentDetailResponse:
    s = request.app.state
    result = await documents_admin.get_document(s.pool, doc_id, ctx, s.cfg, trace_id(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.get("/documents/{doc_id}/versions/{version_id}/diff", summary="검수 대기 판 변경점",
                  responses={
                      200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                      **error_responses({
                          401: None, 403: _DOC_ADMIN_403,
                          404: "NOT_FOUND: 없는 문서·판, 부서 관리자의 소관 밖 문서 또는 열람 권한 없는 A급 문서",
                          409: "REVIEW_VERSION_CHANGED: 대상 판이 이미 검수 대기가 아님",
                          422: None, 500: None, 503: None,
                      }),
                  })
async def admin_get_version_diff(request: Request, response: Response, doc_id: DocIdPath, version_id: UUID,
                                 ctx: DocManager) -> VersionDiffResponse:
    result = await documents_admin.get_version_diff(request.app.state.pool, doc_id, version_id, ctx, trace_id(request),
                                                    ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/versions/{version_id}/approve", summary="검수 대기 판 승인", status_code=202,
                   responses={
                       202: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_403,
                           404: "NOT_FOUND: 없는 문서·판, 부서 관리자의 소관 밖 문서 또는 열람 권한 없는 A급 문서",
                           409: "REVIEW_VERSION_CHANGED: 대상 판이 이미 검수 대기가 아님 · CONFLICT: 진행 중인 복원 작업 상태 경합(RESTORE_RACE) · 내용이 다른 복원 작업 진행 중(RESTORE_IN_PROGRESS, detail.job_id)",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_approve_version(request: Request, response: Response, doc_id: DocIdPath, version_id: UUID,
                                ctx: DocManager, body: OptionalReasonRequest | None = None) -> RestoreJobAcceptedResponse:
    result = await documents_admin.approve_version(request.app.state.pool, doc_id, version_id,
                                                   body or OptionalReasonRequest(), ctx, trace_id(request),
                                                   ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/versions/{version_id}/reject", summary="검수 대기 판 반려",
                   responses={
                       200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_403,
                           404: "NOT_FOUND: 없는 문서·판, 부서 관리자의 소관 밖 문서 또는 열람 권한 없는 A급 문서",
                           409: "REVIEW_VERSION_CHANGED: 대상 판이 이미 검수 대기가 아님",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_reject_version(request: Request, response: Response, doc_id: DocIdPath, version_id: UUID,
                               body: RejectVersionRequest, ctx: DocManager) -> AdminDocumentResponse:
    s = request.app.state
    result = await documents_admin.reject_version(s.pool, doc_id, version_id, body, ctx, s.cfg, trace_id(request),
                                                  ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/abandon", summary="반려된 새 문서 버림",
                   responses={
                       200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_403,
                           404: "NOT_FOUND: 없는 문서 또는 부서 관리자의 소관 밖 문서",
                           409: "CONFLICT: 다듬는 중(draft) 상태가 아님(NOT_DRAFT)",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_abandon_document(request: Request, response: Response, doc_id: DocIdPath,
                                 ctx: DocManager, body: OptionalReasonRequest | None = None) -> AdminDocumentResponse:
    s = request.app.state
    result = await documents_admin.abandon_document(s.pool, doc_id, body or OptionalReasonRequest(), ctx, s.cfg,
                                                    trace_id(request), ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/unpublish", summary="문서 급히 내리기",
                   responses={
                       200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_403,
                           404: "NOT_FOUND: 없는 문서 또는 부서 관리자의 소관 밖 문서",
                           409: "CONFLICT: 내릴 현행 판이 없음(NO_CURRENT)",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_unpublish_document(request: Request, response: Response, doc_id: DocIdPath,
                                   body: UnpublishRequest, ctx: DocManager) -> AdminDocumentResponse:
    s = request.app.state
    result = await documents_admin.unpublish_document(s.pool, doc_id, body, ctx, s.cfg, trace_id(request),
                                                      ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/extend", summary="현행 판 종료일 연장",
                   responses={
                       200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_403,
                           404: "NOT_FOUND: 없는 문서 또는 부서 관리자의 소관 밖 문서",
                           409: "CONFLICT: 연장할 현행 판이 없음(NO_CURRENT)",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_extend_document(request: Request, response: Response, doc_id: DocIdPath,
                                body: ExtendRequest, ctx: DocManager) -> AdminDocumentResponse:
    s = request.app.state
    result = await documents_admin.extend_document(s.pool, doc_id, body, ctx, s.cfg, trace_id(request),
                                                   ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/expire", summary="현행 판 수동 종료",
                   responses={
                       200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_403,
                           404: "NOT_FOUND: 없는 문서 또는 부서 관리자의 소관 밖 문서",
                           409: "CONFLICT: 종료할 현행 판이 없음(NO_CURRENT)",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_expire_document(request: Request, response: Response, doc_id: DocIdPath,
                                ctx: DocManager, body: OptionalReasonRequest | None = None) -> AdminDocumentResponse:
    s = request.app.state
    result = await documents_admin.expire_document(s.pool, doc_id, body or OptionalReasonRequest(), ctx, s.cfg,
                                                   trace_id(request), ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/verify", summary="현행 판 담당자 확인",
                   responses={
                       200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           401: None, 403: _DOC_ADMIN_403,
                           404: "NOT_FOUND: 없는 문서 또는 부서 관리자의 소관 밖 문서",
                           409: "CONFLICT: 확인할 현행 판이 없음(NO_CURRENT)",
                           422: None, 500: None, 503: None,
                       }),
                   })
async def admin_verify_document(request: Request, response: Response, doc_id: DocIdPath,
                                ctx: DocManager) -> AdminDocumentResponse:
    s = request.app.state
    result = await documents_admin.verify_document(s.pool, doc_id, ctx, s.cfg, trace_id(request), ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/rollback", summary="직전 보관 판으로 되돌리기", status_code=202,
                   responses={
                       202: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_ONLY_403,
                           404: "NOT_FOUND: 없는 문서 또는 소속 밖 A급 문서",
                           409: "CONFLICT: 현행 판이 바뀜(CURRENT_CHANGED), 이전 보관 판 없음(NO_PREVIOUS), 퇴사자 폐기 판(PII_PURGED) 또는 내용이 다른 복원 작업 진행 중(RESTORE_IN_PROGRESS, detail.job_id)",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_rollback_version(request: Request, response: Response, doc_id: DocIdPath,
                                 body: RollbackVersionRequest, ctx: DocAdmin) -> RestoreJobAcceptedResponse:
    result = await documents_admin.rollback_version(request.app.state.pool, doc_id, body, ctx, trace_id(request),
                                                    ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/reactivate", summary="보관 판 되살리기", status_code=202,
                   responses={
                       202: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_ONLY_403,
                           404: "NOT_FOUND: 없는 문서·판 또는 소속 밖 A급 문서",
                           409: "CONFLICT: 활성 판이 있음(HAS_ACTIVE), 보관 판이 아님(NOT_ARCHIVED), 퇴사자 폐기 판(PII_PURGED) 또는 내용이 다른 복원 작업 진행 중(RESTORE_IN_PROGRESS, detail.job_id)",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_reactivate_version(request: Request, response: Response, doc_id: DocIdPath,
                                   body: ReactivateVersionRequest, ctx: DocAdmin) -> RestoreJobAcceptedResponse:
    result = await documents_admin.reactivate_version(request.app.state.pool, doc_id, body, ctx, trace_id(request),
                                                      ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.patch("/documents/{doc_id}/acl", summary="열람 값 · 소관 부서 변경",
                    responses={
                        200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                        **error_responses({
                            400: _REASON_400, 401: None, 403: _DOC_ADMIN_ONLY_403,
                            404: "NOT_FOUND: 없는 문서",
                            413: None, 422: None, 500: None, 503: None,
                        }),
                    })
async def admin_update_acl(request: Request, response: Response, doc_id: DocIdPath,
                           body: AclUpdateRequest, ctx: DocAdmin) -> AdminDocumentAclResponse:
    s = request.app.state
    result = await documents_admin.update_acl(s.pool, doc_id, body, ctx, s.cfg, trace_id(request), ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.post("/documents/{doc_id}/acl/rollback", summary="열람 값 · 소관 부서 되돌리기",
                   responses={
                       200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                       **error_responses({
                           400: _REASON_400, 401: None, 403: _DOC_ADMIN_ONLY_403,
                           404: "NOT_FOUND: 없는 문서 또는 없는 감사 기록",
                           409: "CONFLICT: 되돌릴 열람 값이 현재 문서 규칙과 충돌함(ROLLBACK_INVALID)",
                           413: None, 422: None, 500: None, 503: None,
                       }),
                   })
async def admin_rollback_acl(request: Request, response: Response, doc_id: DocIdPath,
                             body: AclRollbackRequest, ctx: DocAdmin) -> AdminDocumentAclResponse:
    s = request.app.state
    result = await documents_admin.rollback_acl(s.pool, doc_id, body, ctx, s.cfg, trace_id(request), ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@admin_router.put("/documents/{doc_id}/discoverable", summary="존재 공개 표시 변경",
                  responses={
                      200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                      **error_responses({
                          401: None, 403: _DOC_ADMIN_403,
                          404: "NOT_FOUND: 없는 문서 또는 부서 관리자의 소관 밖 문서",
                          409: "CONFLICT: B급 문서가 아님(NOT_GRADE_B)",
                          413: None, 422: None, 500: None, 503: None,
                      }),
                  })
async def admin_set_discoverable(request: Request, response: Response, doc_id: DocIdPath,
                                 body: DiscoverableRequest, ctx: DocManager) -> AdminDocumentResponse:
    s = request.app.state
    result = await documents_admin.set_discoverable(s.pool, doc_id, body, ctx, s.cfg, trace_id(request),
                                                    ip=client_ip(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.get("/ui/context", include_in_schema=False)
async def ui_context(request: Request, response: Response, ctx: Ctx) -> dict[str, dict[str, str] | str | bool | None]:
    """WEB 화면의 부서 선택 메뉴에 필요한 정보만 제공한다."""
    response.headers["Cache-Control"] = "private, no-store"
    active = ctx.principal_type == "user" and ctx.status == "ACTIVE"
    return {"departments": dict(request_departments(request) or {}), "account_dept": ctx.dept_code if active else None,
            "authenticated": active}


@router.post("/search/documents", summary="문서·용어 바로 찾기",
             responses=error_responses({401: "UNAUTHENTICATED: 토큰이 틀리거나 만료·위조됨(검색은 비로그인도 됨)", 413: None,
                                        422: "VALIDATION_FAILED: 검색 입력 형식 또는 요청 스키마의 제한을 위반함",
                                        429: None, 500: None, 503: None}))
async def search_documents(body: SearchRequest, request: Request, ctx: Ctx) -> SearchResponse:
    """비로그인도 됨(PUBLIC 만, 약속서 00 2절)."""
    return await run_search(request, ctx, body, trace_id(request))


@router.post("/search/archive", summary="이전 자료 검색",
             responses=error_responses({401: "UNAUTHENTICATED: 유효한 임직원 계정 인증이 필요함",
                                        403: "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정",
                                        413: None, 422: None, 429: None, 500: None,
                                        503: "SERVICE_UNAVAILABLE: 요청자 정보·공용 호출 한도 또는 DB를 확인하지 못함"}))
async def search_archive(body: ArchiveSearchRequest, request: Request,
                         ctx: Annotated[AuthContext, Depends(require_archive_user)]) -> ArchiveSearchResponse:
    tid = trace_id(request)
    await enforce(request, ctx, "archive", tid)
    return await request.app.state.archive.search(body, ctx, tid)


@router.get("/ojt/questions", summary="OJT 추천 질문 보기",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: "UNAUTHENTICATED: 토큰이 틀리거나 만료·위조됨(비로그인은 200 공개 질문)",
                    403: "ACCOUNT_INACTIVE: 중지된 계정(승인 전·거절은 200 공개 질문)",
                    500: None,
                    503: "SERVICE_UNAVAILABLE: 요청자의 계정 상태·정보 또는 추천 질문 설정을 확인하지 못함",
                }),
            })
async def get_ojt_questions(request: Request, response: Response, ctx: Ctx) -> OjtQuestionsResponse:
    """승인 계정은 주 부서 질문(department), 비로그인·시스템·승인 전·거절은 공개 질문(public). 감사·호출 한도(D1) 없음."""
    result = ojt.questions_for(ctx, pin_settings_snapshot(request), trace_id(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/qa/answers", summary="AI OJT 답변 받기",
             responses=error_responses({401: None, 403: "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                                                     "ACCOUNT_INACTIVE: 막힌 계정",
                                        413: None, 422: "VALIDATION_FAILED: 질문 입력 형식 또는 요청 스키마의 제한을 위반함",
                                        429: None, 500: None, 503: None}))
async def qa_answers(body: QARequest, request: Request, ctx: Active) -> QAResponse:
    """승인된 계정(ACTIVE)만(약속서 03B 1절)."""
    return await run_qa(request, ctx, body, trace_id(request))


@router.post("/feedback", summary="답변 신고 접수", status_code=201,
             responses=error_responses({
                 400: ("VALIDATION_FAILED: 신고 입력에 저장할 수 없는 개인정보가 있음", FeedbackValidationError),
                 401: None, 403: "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정",
                 413: None, 422: None, 429: None, 500: None, 503: None}))
async def post_feedback(body: FeedbackRequest, request: Request,
                        ctx: Annotated[AuthContext, Depends(require_feedback_user)]) -> FeedbackAccepted:
    tid = trace_id(request)
    await enforce(request, ctx, "feedback", tid)
    return await feedback.submit(request.app.state.pool, body, ctx, tid)


@router.get("/documents/{doc_id}", summary="원문 보기",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: "UNAUTHENTICATED: 토큰이 틀리거나 만료·위조됨(원문 보기는 비로그인도 됨)",
                    403: ("ACL_DENIED: 승인된 계정이 볼 수 없는 문서이고, 그 문서가 존재 공개 문서임", AclDenied),
                    404: "NOT_FOUND: 없는 문서·없는 판, 볼 수 없는 문서 중 존재 공개가 아닌 것, 비로그인·승인 전 계정이 볼 수 없는 문서, "
                         "볼 수 없는 이전 버전",
                    422: "VALIDATION_FAILED: doc_id·doc_version·chunk_id 모양이 틀리거나 서로 어긋남",
                    429: None, 500: None, 503: None}),
            })
async def get_document(request: Request, response: Response, ctx: Ctx, doc_id: Annotated[PgText, Path(min_length=1, max_length=request_limit("doc_id_max_chars"))],
                       doc_version: Annotated[PgText, Query(min_length=1, max_length=request_limit("doc_version_max_chars"))] | None = None,
                       chunk_id: Annotated[PgText, Query(min_length=1, max_length=request_limit("chunk_id_max_chars"))] | None = None) -> DocumentResponse:
    """원문 보기(documents.md §6). 비로그인도 됨(볼 수 있는 문서만). 요청자마다 범위가 달라 캐시에 남기지 않음."""
    # 구형 이름 version_tag 는 별칭 없이 거부(백엔드 결정 2026-12-02, #55 리뷰): 모르는 쿼리로 무시하면 특정 판 요청이 현행 판 조회로 바뀜
    if "version_tag" in request.query_params:
        raise ApiError(422, "VALIDATION_FAILED", "query.version_tag: 쓰지 않는 이름입니다. doc_version 을 쓰세요.")
    s = request.app.state
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    tid = trace_id(request)
    await enforce(request, ctx, "document", tid)
    return await documents.view(s.engine, s.pool, request_departments(request), s.rules, doc_id, doc_version, chunk_id,
                                ctx, tid, ip=client_ip(request))
