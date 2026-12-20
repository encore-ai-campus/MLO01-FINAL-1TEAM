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
from rag_shared.policy import ADMIN
from rag_shared.policy_settings import DEFAULTS, request_policy
from rag_shared.policy_settings.input_pii_policy import pii_phrase
from rag_shared.rate_limits import user_profile
from rag_shared.workflow_policy import request_workflow_policy as workflow_policy  # 요청에 고정한 스냅샷의 값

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
# Swagger 글은 경로 등록 때 굳으므로 기본값 기준(계획 1.1 D2), 실제 400 문구는 요청 때 값(check_reason)
_REASON_400 = (f"VALIDATION_FAILED: 사유에 {pii_phrase(DEFAULTS['input_pii_policy'].block_types)}가 있음", ReasonValidationError)
DocIdPath = Annotated[PgText, Path(min_length=1, max_length=request_limit("doc_id_max_chars"))]
DeptCodePath = Annotated[PgText, Path(min_length=1, max_length=32)]
ROLE_LIST_FEATURES = ("audit_logs", "ontology", "golden_export")  # admin_features 중 역할 목록 꼴(신고 검수는 역할 → 범위 꼴)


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


def pii_block(request: Request) -> tuple[str, ...]:
    """요청에 고정한 스냅샷의 막을 개인정보 종류(`input_pii_policy.block_types`)."""
    return request_policy(request, "input_pii_policy").block_types


def feedback_review_scope(request: Request, role: str | None) -> str | None:
    """요청에 고정한 스냅샷 `admin_features.feedback_review.roles` 의 그 역할 범위(`all` · `own_dept`), 표에 없으면 None."""
    rule = request_policy(request, "admin_features").feedback_review.roles.get(role)
    return rule.scope if rule is not None else None


async def require_review_manager(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    scope = feedback_review_scope(request, ctx.role)
    if scope is None:
        raise ApiError(403, "ROLE_REQUIRED", "신고 검수 권한이 필요합니다.")
    if scope == "own_dept" and (not isinstance(ctx.dept_code, str) or not ctx.dept_code.strip()):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")
    _check_feedback_pack(request, ctx)
    if REVIEW_LIMIT_DEFAULT is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "신고 검수 목록의 요청 한도 설정을 확인하지 못했습니다.")
    return ctx


def require_feature(feature: str):
    """역할 목록 기능(`audit_logs` · `ontology` · `golden_export`)의 의존성: 요청에 고정한 스냅샷 `admin_features.<기능>.roles`
    에 역할이 없거나 목록이 비어 끈 기능이면 403 ROLE_REQUIRED(계획 1.2)."""
    if feature not in ROLE_LIST_FEATURES:
        raise ValueError(f"역할 목록 기능이 아님: {feature}")

    async def dependency(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
        if ctx.role not in getattr(request_policy(request, "admin_features"), feature).roles:
            raise ApiError(403, "ROLE_REQUIRED", "이 기능의 권한이 필요합니다.")
        return ctx
    return dependency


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
    if ctx.role != ADMIN:
        raise ApiError(403, "ROLE_REQUIRED", "전사 관리자 권한이 필요합니다.")
    return ctx


async def require_feedback_admin(request: Request,
                                 ctx: Annotated[AuthContext, Depends(require_feature("golden_export"))]) -> AuthContext:
    """Golden QA 후보 내보내기: 설정 `admin_features.golden_export.roles`(기본 ADMIN) + 활성 팩(인용 계보를 활성 팩으로 봄)."""
    _check_feedback_pack(request, ctx)
    return ctx


DocReviewer = Annotated[AuthContext, Depends(require_doc_reviewer)]
DocManager = Annotated[AuthContext, Depends(require_doc_manager)]
DocAdmin = Annotated[AuthContext, Depends(require_doc_admin)]
