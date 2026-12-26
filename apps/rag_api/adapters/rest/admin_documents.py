"""문서 관리 REST 서브 라우터(`/admin/v1/documents/*`, 16경로)."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response

from rag_api.adapters.rest.deps import (
    DocAdmin,
    DocIdPath,
    DocManager,
    DocReviewer,
    _DOC_ADMIN_403,
    _DOC_ADMIN_ONLY_403,
    _DOC_REVIEW_403,
    _PRIVATE_NO_STORE,
    _PRIVATE_NO_STORE_HEADERS,
    _REASON_400,
    pii_block,
    review_cycle,
    workflow_policy,
)
from rag_api.contracts.common import trace_id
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
    RejectVersionRequest,
    RestoreJobAcceptedResponse,
    RestoreJobStatusResponse,
    RollbackVersionRequest,
    UnpublishRequest,
    VersionDiffResponse,
)
from rag_api.documents import admin as documents_admin
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses

router = APIRouter()


@router.get("/documents", summary="문서 관리 목록",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({401: None, 403: _DOC_REVIEW_403, 422: None, 500: None, 503: None}),
            })
async def admin_list_documents(request: Request, response: Response, filters: Annotated[DocumentListQuery, Query()],
                               ctx: DocReviewer) -> AdminDocumentListResponse:
    s = request.app.state
    result = await documents_admin.list_documents(s.pool, filters, ctx, review_cycle(request), trace_id(request),
                                                  policy=workflow_policy(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.get("/documents/restore-jobs/{job_id}", summary="복원 작업 결과 조회",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None, 403: _DOC_REVIEW_403,
                    404: "NOT_FOUND: 없는 복원 작업, 권한 범위 밖 작업 또는 열람 권한 없는 A급 문서 작업",
                    422: None, 500: None, 503: None,
                }),
            })
async def admin_get_restore_job(request: Request, response: Response, job_id: UUID,
                                ctx: DocReviewer) -> RestoreJobStatusResponse:
    result = await documents_admin.get_restore_job(request.app.state.pool, job_id, ctx, trace_id(request),
                                                   ip=client_ip(request), policy=workflow_policy(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.get("/documents/{doc_id}", summary="문서 관리 상세",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None, 403: _DOC_REVIEW_403,
                    404: "NOT_FOUND: 없는 문서, 권한 범위 밖 문서 또는 열람 권한 없는 A급 문서",
                    422: None, 500: None, 503: None,
                }),
            })
async def admin_get_document(request: Request, response: Response, doc_id: DocIdPath,
                             ctx: DocReviewer) -> AdminDocumentDetailResponse:
    s = request.app.state
    result = await documents_admin.get_document(s.pool, doc_id, ctx, review_cycle(request), trace_id(request),
                                                ip=client_ip(request), policy=workflow_policy(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.get("/documents/{doc_id}/versions/{version_id}/diff", summary="검수 대기 판 변경점",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: None, 403: _DOC_REVIEW_403,
                    404: "NOT_FOUND: 없는 문서·판, 검수 범위 밖 문서 또는 열람 권한 없는 A급 문서",
                    409: "REVIEW_VERSION_CHANGED: 대상 판이 이미 검수 대기가 아님",
                    422: None, 500: None, 503: None,
                }),
            })
async def admin_get_version_diff(request: Request, response: Response, doc_id: DocIdPath, version_id: UUID,
                                 ctx: DocReviewer) -> VersionDiffResponse:
    result = await documents_admin.get_version_diff(request.app.state.pool, doc_id, version_id, ctx, trace_id(request),
                                                    ip=client_ip(request), policy=workflow_policy(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/versions/{version_id}/approve", summary="검수 대기 판 승인", status_code=202,
             responses={
                 202: {"headers": _PRIVATE_NO_STORE_HEADERS},
                 **error_responses({
                     400: _REASON_400, 401: None, 403: _DOC_REVIEW_403,
                     404: "NOT_FOUND: 없는 문서·판, 검수 범위 밖 문서 또는 열람 권한 없는 A급 문서",
                     409: "REVIEW_VERSION_CHANGED: 대상 판이 이미 검수 대기가 아님 · CONFLICT: 진행 중인 복원 작업 상태 경합(RESTORE_RACE) · 내용이 다른 복원 작업 진행 중(RESTORE_IN_PROGRESS, detail.job_id) · 문서 열람 범위가 대기 판보다 넓음(APPROVAL_ACL_CONFLICT)",
                     413: None, 422: None, 500: None, 503: None,
                 }),
             })
async def admin_approve_version(request: Request, response: Response, doc_id: DocIdPath, version_id: UUID,
                                ctx: DocReviewer, body: OptionalReasonRequest | None = None) -> RestoreJobAcceptedResponse:
    result = await documents_admin.approve_version(request.app.state.pool, doc_id, version_id,
                                                   body or OptionalReasonRequest(), ctx, trace_id(request),
                                                   ip=client_ip(request), policy=workflow_policy(request),
                                                   pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/versions/{version_id}/reject", summary="검수 대기 판 반려",
             responses={
                 200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                 **error_responses({
                     400: _REASON_400, 401: None, 403: _DOC_REVIEW_403,
                     404: "NOT_FOUND: 없는 문서·판, 검수 범위 밖 문서 또는 열람 권한 없는 A급 문서",
                     409: "REVIEW_VERSION_CHANGED: 대상 판이 이미 검수 대기가 아님",
                     413: None, 422: None, 500: None, 503: None,
                 }),
             })
async def admin_reject_version(request: Request, response: Response, doc_id: DocIdPath, version_id: UUID,
                               body: RejectVersionRequest, ctx: DocReviewer) -> AdminDocumentResponse:
    s = request.app.state
    result = await documents_admin.reject_version(s.pool, doc_id, version_id, body, ctx, review_cycle(request), trace_id(request),
                                                  ip=client_ip(request), policy=workflow_policy(request),
                                                  pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/abandon", summary="반려된 새 문서 버림",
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
    result = await documents_admin.abandon_document(s.pool, doc_id, body or OptionalReasonRequest(), ctx, review_cycle(request),
                                                    trace_id(request), ip=client_ip(request), policy=workflow_policy(request),
                                                    pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/unpublish", summary="문서 급히 내리기",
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
    result = await documents_admin.unpublish_document(s.pool, doc_id, body, ctx, review_cycle(request), trace_id(request),
                                                      ip=client_ip(request), policy=workflow_policy(request),
                                                      pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/extend", summary="현행 판 종료일 연장",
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
    result = await documents_admin.extend_document(s.pool, doc_id, body, ctx, review_cycle(request), trace_id(request),
                                                   ip=client_ip(request), policy=workflow_policy(request),
                                                   pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/expire", summary="현행 판 수동 종료",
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
    result = await documents_admin.expire_document(s.pool, doc_id, body or OptionalReasonRequest(), ctx, review_cycle(request),
                                                   trace_id(request), ip=client_ip(request), policy=workflow_policy(request),
                                                   pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/verify", summary="현행 판 담당자 확인",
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
    result = await documents_admin.verify_document(s.pool, doc_id, ctx, review_cycle(request), trace_id(request), ip=client_ip(request),
                                                   policy=workflow_policy(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/rollback", summary="직전 보관 판으로 되돌리기", status_code=202,
             responses={
                 202: {"headers": _PRIVATE_NO_STORE_HEADERS},
                 **error_responses({
                     400: _REASON_400, 401: None, 403: _DOC_ADMIN_ONLY_403,
                     404: "NOT_FOUND: 없는 문서 또는 소속 밖 A급 문서 · 판",
                     409: "CONFLICT: 현행 판이 바뀜(CURRENT_CHANGED), 이전 보관 판 없음(NO_PREVIOUS), 퇴사자 폐기 판(PII_PURGED), 판의 등급 · 열람 부서를 읽을 수 없음(RESTORE_ACL_UNREADABLE), 문서와 판의 열람 부서가 겹치지 않음(RESTORE_ACL_CONFLICT) 또는 내용이 다른 복원 작업 진행 중(RESTORE_IN_PROGRESS, detail.job_id)",
                     413: None, 422: None, 500: None, 503: None,
                 }),
             })
async def admin_rollback_version(request: Request, response: Response, doc_id: DocIdPath,
                                 body: RollbackVersionRequest, ctx: DocAdmin) -> RestoreJobAcceptedResponse:
    result = await documents_admin.rollback_version(request.app.state.pool, doc_id, body, ctx, trace_id(request),
                                                    ip=client_ip(request), policy=workflow_policy(request),
                                                    pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/reactivate", summary="보관 판 되살리기", status_code=202,
             responses={
                 202: {"headers": _PRIVATE_NO_STORE_HEADERS},
                 **error_responses({
                     400: _REASON_400, 401: None, 403: _DOC_ADMIN_ONLY_403,
                     404: "NOT_FOUND: 없는 문서·판 또는 소속 밖 A급 문서 · 판",
                     409: "CONFLICT: 활성 판이 있음(HAS_ACTIVE), 보관 판이 아님(NOT_ARCHIVED), 퇴사자 폐기 판(PII_PURGED), 판의 등급 · 열람 부서를 읽을 수 없음(RESTORE_ACL_UNREADABLE), 문서와 판의 열람 부서가 겹치지 않음(RESTORE_ACL_CONFLICT) 또는 내용이 다른 복원 작업 진행 중(RESTORE_IN_PROGRESS, detail.job_id)",
                     413: None, 422: None, 500: None, 503: None,
                 }),
             })
async def admin_reactivate_version(request: Request, response: Response, doc_id: DocIdPath,
                                   body: ReactivateVersionRequest, ctx: DocAdmin) -> RestoreJobAcceptedResponse:
    result = await documents_admin.reactivate_version(request.app.state.pool, doc_id, body, ctx, trace_id(request),
                                                      ip=client_ip(request), policy=workflow_policy(request),
                                                      pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.patch("/documents/{doc_id}/acl", summary="열람 값 · 소관 부서 변경",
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
    result = await documents_admin.update_acl(s.pool, doc_id, body, ctx, review_cycle(request), trace_id(request), ip=client_ip(request),
                                              policy=workflow_policy(request),
                                   pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.post("/documents/{doc_id}/acl/rollback", summary="열람 값 · 소관 부서 되돌리기",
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
    result = await documents_admin.rollback_acl(s.pool, doc_id, body, ctx, review_cycle(request), trace_id(request), ip=client_ip(request),
                                                policy=workflow_policy(request),
                                   pii_block=pii_block(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result


@router.put("/documents/{doc_id}/discoverable", summary="존재 공개 표시 변경",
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
    result = await documents_admin.set_discoverable(s.pool, doc_id, body, ctx, review_cycle(request), trace_id(request),
                                                    ip=client_ip(request), policy=workflow_policy(request))
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    return result
