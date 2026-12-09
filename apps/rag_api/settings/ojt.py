"""OJT 추천 질문 조회(설정 API 구현 계획 v0.5 4절 B · 명세 v0.5 2.1)."""
from typing import Literal
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.ojt import OjtQuestionsResponse
from rag_api.settings.departments import sanitize_questions
from rag_api.settings.snapshot import AppSettingsSnapshot
from rag_shared.errors import CheckFailed
from rag_shared.rate_limits import user_profile


def _actor_unavailable(reason: str) -> ApiError:
    return ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 계정 정보를 확인하지 못했습니다.")


def resolve_actor(ctx: AuthContext) -> tuple[Literal["department", "public"], str | None]:
    """요청자의 OJT 대상(department · public)과 주 부서를 판정합니다. 컨텍스트가 불완전하면 503(원인 체이닝)."""
    if not isinstance(ctx, AuthContext):
        raise _actor_unavailable("ctx_type") from CheckFailed("인증 컨텍스트가 AuthContext 가 아님")
    if ctx.principal_type in ("anonymous", "system"):
        if any(v is not None for v in (ctx.user_id, ctx.status, ctx.role, ctx.dept_code)) or ctx.extra_depts:
            raise _actor_unavailable("non_user_fields") from CheckFailed("비사용자 컨텍스트에 사용자 값이 있음")
        return "public", None
    if ctx.principal_type == "user" and isinstance(ctx.status, str):
        if ctx.status in ("PENDING", "REVISION_REQ", "REJECTED") and isinstance(ctx.user_id, UUID):
            return "public", None
        if (ctx.status == "ACTIVE" and user_profile(ctx) is not None
                and (ctx.dept_code is None
                     or (isinstance(ctx.dept_code, str) and bool(ctx.dept_code.strip()) and ctx.dept_code == ctx.dept_code.strip()))):
            return "department", ctx.dept_code
    raise _actor_unavailable("incomplete_user") from CheckFailed("사용자 컨텍스트의 상태 · 역할 · 주 부서가 불완전함")


def questions_for(ctx: AuthContext, snapshot: AppSettingsSnapshot | None, trace_id: str) -> OjtQuestionsResponse:
    """스냅샷 단일 경로에서 승인 직원 부서 질문 또는 비로그인·승인 전·거절 공개 질문을 반환합니다."""
    audience, dept_code = resolve_actor(ctx)
    if audience == "public":
        if snapshot is None:
            raise ApiError(503, "SERVICE_UNAVAILABLE", "추천 질문 설정 정보를 확인하지 못했습니다.") from CheckFailed(
                "설정 스냅샷이 없음"
            )
        return OjtQuestionsResponse(
            audience="public",
            dept_code=None,
            questions=list(sanitize_questions(snapshot.public_ojt_questions)),
            trace_id=trace_id,
        )
    if dept_code is None:
        return OjtQuestionsResponse(audience="department", dept_code=None, questions=[], trace_id=trace_id)
    if snapshot is None or snapshot.qa_departments is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "부서 추천 질문 정보를 확인하지 못했습니다.") from CheckFailed(
            "부서 추천 질문 스냅샷이 없음"
        )
    return OjtQuestionsResponse(
        audience="department",
        dept_code=dept_code,
        questions=list(sanitize_questions(snapshot.qa_departments.ojt_questions.get(dept_code))),
        trace_id=trace_id,
    )
