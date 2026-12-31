"""REST 라우터 공용 인증·권한 의존성, 경로 파라미터 타입, 응답 헤더·오류 설명 상수."""
from typing import Annotated

from fastapi import Depends, Path, Request

from rag_api.auth import context
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, PgText, trace_id
from rag_api.contracts.documents_admin import ReasonValidationError
from rag_api.documents.admin import Access
from rag_shared.audit import client_ip
from rag_shared.auth_context import pinned_active_pack
from rag_shared.errors import NOT_ALLOWED
from rag_shared.policy import ADMIN
from rag_shared.policy.permission import Action, Granted, granted, permitted
from rag_shared.policy.who import has_role
from rag_shared.policy_settings import DEFAULTS, request_policy, request_reader
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.policy_settings.input_pii_policy import pii_phrase
from rag_shared.rate_limits import user_profile
from rag_shared.source_check import DEPT_CODE_MAX, DOC_ID_MAX
from rag_shared.workflow_policy import upload_review_policy  # 요청에 고정한 스냅샷의 값

Ctx = Annotated[AuthContext, Depends(context.get_auth_context)]
Active = Annotated[AuthContext, Depends(context.require_active)]  # 승인된 계정만. 본문 검증보다 먼저 401·403
_PRIVATE_NO_STORE = "private, no-store"
_PRIVATE_NO_STORE_HEADERS = {"Cache-Control": {"schema": {"type": "string", "const": _PRIVATE_NO_STORE}}}
_DOC_ADMIN_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                  "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 문서 관리 권한 필요")
_DOC_REVIEW_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                   "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 문서 검수 권한 필요 또는 본인 업로드 승인·반려 차단")
_DOC_ADMIN_ONLY_403 = ("ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                       "ACCOUNT_INACTIVE: 막힌 계정 · ROLE_REQUIRED: 이 기능의 권한 필요")
# Swagger 글은 경로 등록 때 굳으므로 기본값 기준(계획 1.1 D2), 실제 400 문구는 요청 때 값(check_reason)
_REASON_400 = (f"VALIDATION_FAILED: 사유에 {pii_phrase(DEFAULTS['input_pii_policy'].block_types)}가 있음", ReasonValidationError)
DocIdPath = Annotated[PgText, Path(min_length=1, max_length=DOC_ID_MAX)]
DeptCodePath = Annotated[PgText, Path(min_length=1, max_length=DEPT_CODE_MAX)]
ROLE_LIST_FEATURES = ("audit_logs", "ontology", "golden_export")  # admin_features 중 역할 목록 꼴(신고 검수는 역할 → 범위 꼴)


async def require_trusted_active(ctx: Ctx) -> AuthContext:
    if isinstance(ctx, AuthContext):
        if ctx.principal_type in ("anonymous", "system"):
            raise context.unauthenticated()
        if (ctx.principal_type == "user" and isinstance(ctx.status, str)
                and (ctx.status != "ACTIVE" or isinstance(ctx.role, str)) and user_profile(ctx) is not None):
            return await context.require_active(ctx)
    raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 계정 정보를 확인하지 못했습니다.")


def _check_feedback_pack(request: Request, ctx: AuthContext) -> None:
    pack = getattr(ctx, "active_pack", None)
    if not isinstance(pack, str) or not pack.strip() or pack != pinned_active_pack(request):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 활성 팩을 확인하지 못했습니다.")


async def require_feedback_user(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    _check_feedback_pack(request, ctx)
    return ctx


def review_cycle(request: Request) -> DocumentReviewCycle:
    return request_policy(request, "document_review_cycle")


def pii_block(request: Request) -> tuple[str, ...]:
    """요청에 고정한 스냅샷의 막을 개인정보 종류(`input_pii_policy.block_types`)."""
    return request_policy(request, "input_pii_policy").block_types


def feedback_review_scope(request: Request, ctx: AuthContext) -> str | None:
    """요청에 고정한 스냅샷 `admin_features.feedback_review.roles` 의 그 역할 범위(`all` · `own_dept`), 표에 없으면 None. 전사 관리자는 늘 모든 신고."""
    if has_role(ctx):
        return "all"
    rule = request_policy(request, "admin_features").feedback_review.roles.get(ctx.role)
    return rule.scope if rule is not None else None


async def require_review_manager(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    scope = feedback_review_scope(request, ctx)
    if scope is None:
        raise ApiError(403, "ROLE_REQUIRED", "신고 검수 권한이 필요합니다.")
    if scope == "own_dept" and (not isinstance(ctx.dept_code, str) or not ctx.dept_code.strip()):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")
    _check_feedback_pack(request, ctx)
    return ctx


def require_feature(feature: str):
    """역할 목록 기능(`audit_logs` · `ontology` · `golden_export`)의 의존성: 요청에 고정한 스냅샷 `admin_features.<기능>.roles`
    에 역할이 없거나 목록이 비어 끈 기능이면 403 ROLE_REQUIRED(계획 1.2). 전사 관리자는 적혀 있지 않아도 됨."""
    if feature not in ROLE_LIST_FEATURES:
        raise ValueError(f"역할 목록 기능이 아님: {feature}")

    async def dependency(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
        if not has_role(ctx, getattr(request_policy(request, "admin_features"), feature).roles):
            raise ApiError(403, "ROLE_REQUIRED", "이 기능의 권한이 필요합니다.")
        return ctx
    return dependency


def doc_access(request: Request, ctx: AuthContext) -> Access:
    """문서 관리를 부른 사람과 그 사람에게 맞는 회사 규칙."""
    if ctx.system_admin:
        raise ApiError(403, "ROLE_REQUIRED", NOT_ALLOWED)
    policy = upload_review_policy(request)
    who = request_reader(request, ctx)
    return Access(who, manage=granted(who, request_policy(request, "document_permissions").rules), review=granted(who, policy.review_rules),
                  review_policy=policy, trace_id=trace_id(request), ip=client_ip(request))


def _check_dept(g: Granted) -> None:
    if g.needs_dept:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")


async def require_doc_reader(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> Access:
    """목록 · 상세 · 검수: 관리나 검수 규칙이 하나라도 맞는 사람. 어느 문서인지는 읽을 때 봄."""
    who = doc_access(request, ctx)
    if not (who.manage.rules or who.review.rules):
        raise ApiError(403, "ROLE_REQUIRED", NOT_ALLOWED)
    _check_dept(Granted(who.reader, (*who.manage.rules, *who.review.rules)))  # 합쳐서 봄: 한쪽 규칙으로 바꿀 수 있는 문서는 보여야 함
    return who


def require_action(*actions: Action):
    """문서를 바꾸는 요청: 이 가운데 한 행위라도 열려 있는 사람. 그 문서에 되는지는 읽은 뒤에 봄."""
    async def dependency(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> Access:
        who = doc_access(request, ctx)
        if not permitted(who.manage, *actions):
            raise ApiError(403, "ROLE_REQUIRED", NOT_ALLOWED)
        _check_dept(who.manage)
        return who
    return dependency


async def require_doc_manager(ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    """추천 질문(OJT)의 관리 화면. 문서 관리는 `require_action`."""
    if not has_role(ctx, (ADMIN, "DEPT_MANAGER")):
        raise ApiError(403, "ROLE_REQUIRED", "문서 관리 권한이 필요합니다.")
    if not has_role(ctx, (ADMIN,)) and (not isinstance(ctx.dept_code, str) or not ctx.dept_code.strip()):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")
    return ctx


async def require_doc_admin(ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
    if not has_role(ctx, (ADMIN,)):
        raise ApiError(403, "ROLE_REQUIRED", "이 기능의 권한이 필요합니다.")
    return ctx


async def require_feedback_admin(request: Request,
                                 ctx: Annotated[AuthContext, Depends(require_feature("golden_export"))]) -> AuthContext:
    """Golden QA 후보 내보내기: 설정 `admin_features.golden_export.roles`(기본 ADMIN) + 활성 팩(인용 계보를 활성 팩으로 봄)."""
    _check_feedback_pack(request, ctx)
    return ctx


DocReader = Annotated[Access, Depends(require_doc_reader)]
DocManager = Annotated[AuthContext, Depends(require_doc_manager)]
DocAdmin = Annotated[AuthContext, Depends(require_doc_admin)]
