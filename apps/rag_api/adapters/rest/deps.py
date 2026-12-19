"""REST 라우터 공용 인증·권한 의존성, 경로 파라미터 타입, 응답 헤더·오류 설명 상수."""
from typing import Annotated

from fastapi import Depends, Path, Request

from rag_api.auth import context
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, PgText
from rag_api.contracts.documents_admin import ReasonValidationError
from rag_api.contracts.feedback import ANSWER_MAX
from rag_api.contracts.feedback_review import REVIEW_LIMIT_DEFAULT
from rag_api.contracts.search import ARCHIVE_LIMIT_DEFAULT
from rag_shared.auth_context import pinned_active_pack
from rag_shared.limit_settings import request_limit
from rag_shared.rate_limits import user_profile
from rag_shared.workflow_policy import DocumentWorkflowPolicy, startup_workflow_policy

Ctx = Annotated[AuthContext, Depends(context.get_auth_context)]
Active = Annotated[AuthContext, Depends(context.require_active)]  # 승인된 계정만. 본문 검증보다 먼저 401·403
_PRIVATE_NO_STORE = "private, no-store"
_PRIVATE_NO_STORE_HEADERS = {"Cache-Control": {"schema": {"type": "string", "const": _PRIVATE_NO_STORE}}}
_DOC_ADMIN_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                  "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 문서 관리 권한 필요")
_DOC_REVIEW_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                   "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 문서 검수 권한 필요 또는 본인 업로드 승인·반려 차단")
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


def workflow_policy(request: Request) -> DocumentWorkflowPolicy:
    return getattr(request.app.state, "workflow_policy", None) or startup_workflow_policy()


async def require_doc_reviewer(
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_trusted_active)],
) -> AuthContext:
    policy = workflow_policy(request)
    if not policy.has_any_review_access(ctx):
        raise ApiError(403, "ROLE_REQUIRED", "문서 검수 권한이 필요합니다.")
    if ctx.role == "DEPT_MANAGER" and (not isinstance(ctx.dept_code, str) or not ctx.dept_code.strip()):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")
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


async def require_feedback_admin(request: Request, ctx: Annotated[AuthContext, Depends(require_doc_admin)]) -> AuthContext:
    """Golden QA 후보 내보내기: ADMIN + 활성 팩(인용 계보를 활성 팩으로 봄)."""
    _check_feedback_pack(request, ctx)
    return ctx


DocReviewer = Annotated[AuthContext, Depends(require_doc_reviewer)]
DocManager = Annotated[AuthContext, Depends(require_doc_manager)]
DocAdmin = Annotated[AuthContext, Depends(require_doc_admin)]
