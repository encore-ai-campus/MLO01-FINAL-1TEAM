"""OJT 추천 질문 조회(설정 API 구현 계획 v0.2 4절 B)."""
from typing import Literal
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.ojt import OjtQuestionsResponse
from rag_api.settings.departments import QADepartments
from rag_shared.rate_limits import user_profile


def resolve_actor(ctx: AuthContext) -> tuple[Literal["department", "public"], str | None]:
    """요청자의 OJT 대상(department · public)과 주 부서를 판정합니다. 컨텍스트가 불완전하면 부서 자료 조회 전에 503."""
    if not isinstance(ctx, AuthContext):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 계정 정보를 확인하지 못했습니다.")
    if ctx.principal_type in ("anonymous", "system"):
        if any(v is not None for v in (ctx.user_id, ctx.status, ctx.role, ctx.dept_code)) or ctx.extra_depts:
            raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 계정 정보를 확인하지 못했습니다.")
        return "public", None
    if ctx.principal_type == "user" and isinstance(ctx.status, str):
        if ctx.status in ("PENDING", "REVISION_REQ", "REJECTED") and isinstance(ctx.user_id, UUID):
            return "public", None
        if (ctx.status == "ACTIVE" and user_profile(ctx) is not None
                and (ctx.dept_code is None
                     or (isinstance(ctx.dept_code, str) and bool(ctx.dept_code.strip()) and ctx.dept_code == ctx.dept_code.strip()))):
            return "department", ctx.dept_code
    raise ApiError(503, "SERVICE_UNAVAILABLE", "요청자의 계정 정보를 확인하지 못했습니다.")


def _valid_questions(raw: object) -> list[str]:
    """문자열 배열만 순서 그대로 반환합니다. 잘못 저장된 객체·혼합 배열은 빈 목록으로 처리합니다."""
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return list(raw)
    return []


def questions_for(ctx: AuthContext, qa_departments: QADepartments | None, trace_id: str) -> OjtQuestionsResponse:
    audience, dept_code = resolve_actor(ctx)
    if audience == "public":
        # shortcut: 공개 추천 질문 저장소 미확정이라 지금은 빈 목록, 메인기획 · DBA 회신 뒤 설정 표에서 읽음
        return OjtQuestionsResponse(audience="public", dept_code=None, questions=[], trace_id=trace_id)
    if dept_code is None:
        return OjtQuestionsResponse(audience="department", dept_code=None, questions=[], trace_id=trace_id)
    if qa_departments is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "부서 추천 질문 정보를 확인하지 못했습니다.")
    return OjtQuestionsResponse(
        audience="department",
        dept_code=dept_code,
        questions=_valid_questions(qa_departments.ojt_questions.get(dept_code)),
        trace_id=trace_id,
    )
