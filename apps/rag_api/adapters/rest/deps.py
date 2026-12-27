"""REST 라우터 공용 인증·권한 의존성, 경로 파라미터 타입, 응답 헤더·오류 설명 상수."""
from typing import Annotated

from fastapi import Depends, Path, Request

from rag_api.auth import context
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, PgText, trace_id
from rag_api.contracts.documents_admin import ReasonValidationError
from rag_api.documents.admin import Access
from rag_api.settings.display import request_display
from rag_shared.audit import client_ip
from rag_shared.auth_context import pinned_active_pack
from rag_shared.errors import ACCOUNT_403, NOT_ALLOWED
from rag_shared.policy.features import FEATURES, Feature, Features, features
from rag_shared.policy.permission import Action, Granted, granted, permitted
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
_DOC_ADMIN_403 = ACCOUNT_403 + " · ROLE_REQUIRED: 문서 관리 권한 필요"
_DOC_REVIEW_403 = ACCOUNT_403 + " · ROLE_REQUIRED: 문서 검수 권한 필요 또는 본인 업로드 승인·반려 차단"
_FEATURE_403 = ACCOUNT_403 + " · ROLE_REQUIRED: 이 기능의 권한 필요"
# Swagger 글은 경로 등록 때 굳으므로 기본값 기준(계획 1.1 D2), 실제 400 문구는 요청 때 값(check_reason)
_REASON_400 = (f"VALIDATION_FAILED: 사유에 {pii_phrase(DEFAULTS['input_pii_policy'].block_types)}가 있음", ReasonValidationError)
DocIdPath = Annotated[PgText, Path(min_length=1, max_length=DOC_ID_MAX)]
DeptCodePath = Annotated[PgText, Path(min_length=1, max_length=DEPT_CODE_MAX)]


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


def request_features(request: Request, ctx: AuthContext) -> Features:
    """요청에 고정한 `feature_permissions` 에서 이 사람이 하는 관리 화면의 일. 경로의 문과 화면의 목록(`ui/context`)이 같이 씀."""
    return features(request_reader(request, ctx), request_policy(request, "feature_permissions").rules)


def _no_dept() -> ApiError:
    return ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 주 부서를 확인하지 못했습니다.")


def require_feature(*asked: Feature):
    """이 가운데 하나라도 하는 사람. 어느 부서까지인지는 경로가 `request_features(...).depts` 로 봄."""
    if unknown := set(asked) - set(FEATURES):
        raise ValueError(f"모르는 일: {unknown}")

    async def dependency(request: Request, ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> AuthContext:
        mine = request_features(request, ctx)
        found = [feature for feature in asked if mine.may(feature)]
        if not found:
            raise ApiError(403, "ROLE_REQUIRED", "이 기능의 권한이 필요합니다.")
        if all(mine.needs_dept(feature) for feature in found):
            raise _no_dept()
        return ctx
    return dependency


def require_feature_in_pack(feature: Feature):
    """그 일을 하고 활성 팩도 맞는 사람(신고 검수 · Golden QA 후보 내보내기: 인용 계보를 활성 팩으로 봄)."""
    async def dependency(request: Request, ctx: Annotated[AuthContext, Depends(require_feature(feature))]) -> AuthContext:
        _check_feedback_pack(request, ctx)
        return ctx
    return dependency


def doc_access(request: Request, ctx: AuthContext) -> Access:
    """문서 관리를 부른 사람과 그 사람에게 맞는 회사 규칙."""
    policy = upload_review_policy(request)
    who = request_reader(request, ctx)
    return Access(who, manage=granted(who, request_policy(request, "document_permissions").rules), review=granted(who, policy.review_rules),
                  review_policy=policy, trace_id=trace_id(request), ip=client_ip(request),
                  conflict_policy=request_display(request).conflict_policy)


def inbox_jobs(request: Request, ctx: AuthContext) -> list[Granted]:
    """할 일 목록에 할 일이 올 수 있는 일마다, 이 사람에게 맞는 규칙. 경로의 문과 화면의 메뉴(`ui/context`)가 같이 씀."""
    who, mine = doc_access(request, ctx), request_features(request, ctx)
    documents = Granted(who.reader, (*who.manage.rules, *who.review.rules))  # `require_doc_reader` 와 같이 합쳐서 봄
    return [documents, *(mine.granted_for(feature) for feature in ("edit_dictionary", "review_feedback", "review_knowledge"))]


def _check_dept(g: Granted) -> None:
    if g.needs_dept:
        raise _no_dept()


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


DocReader = Annotated[Access, Depends(require_doc_reader)]
