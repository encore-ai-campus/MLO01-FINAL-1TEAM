"""사용자 공개·임직원 REST 서브 라우터(`/api/v1/*`, 8라우트 / OpenAPI 7경로)."""
from typing import Annotated, Any, get_args

from fastapi import APIRouter, Depends, Query, Request, Response

from rag_api.accounts.people import can_change_roles
from rag_api.adapters.qa import run_qa
from rag_api.adapters.rest.deps import (
    Active,
    Ctx,
    DocIdPath,
    _PRIVATE_NO_STORE,
    _PRIVATE_NO_STORE_HEADERS,
    inbox_jobs,
    pii_policy,
    request_features,
    require_feedback_user,
    require_trusted_active,
    upload_review_policy,
)
from rag_api.adapters.search import run_search
from rag_api.auth.context import AuthContext
from rag_api.capture.routes import capture_open
from rag_api.contracts.common import ApiError, PgText, trace_id
from rag_api.contracts.documents import AclDenied, DocumentComparison, DocumentResponse
from rag_api.contracts.feedback import FeedbackAccepted, FeedbackRequest, FeedbackValidationError
from rag_api.contracts.ojt import OjtQuestionsResponse
from rag_api.contracts.qa import QARequest, QAResponse
from rag_api.contracts.search import ArchiveSearchRequest, ArchiveSearchResponse, SearchRequest, SearchResponse
from rag_api.documents import service as documents
from rag_api.documents.compare import compare
from rag_api.feedback import service as feedback
from rag_api.knowledge_engine.ports import ArchiveQuery
from rag_api.settings import ojt
from rag_api.settings.display import request_display
from rag_api.settings.snapshot import request_departments
from rag_api.shared.question_pii import without_pii
from rag_shared import rate_limits
from rag_shared.audit import client_ip
from rag_shared.auth_context import pin_settings_snapshot
from rag_shared.current_version import today_kst
from rag_shared.errors import ACCOUNT_403, CLOSED_403, AccountClosed, error_responses
from rag_shared.policy.features import FEATURES
from rag_shared.policy.permission import Action, granted, permitted
from rag_shared.policy_settings import request_policy, request_reader, role_policy
from rag_shared.policy_settings.document_permissions import ManageAction
from rag_shared.source_check import CHUNK_ID_MAX, DOC_VERSION_MAX
from rag_shared.workflow_policy import capabilities_for

router = APIRouter()
# 화면의 입력칸이 쓰는 한도만. 비로그인도 받는 경로라 관리용 값(감사 내려받기 행 수 등)은 내지 않음
UI_LIMITS = frozenset((
    "search_query_max_chars", "qa_question_max_chars", "feedback_comment_max_chars", "ojt_question_max_chars",
    "ojt_dept_questions_max", "ojt_public_questions_min", "ojt_public_questions_max", "reason_max_chars",
    "document_query_max_chars", "concept_query_max_chars", "concept_term_max_chars", "concept_synonyms_max_items",
    "concept_description_max_chars", "upload_max_bytes",
))


@router.get("/ui/context", include_in_schema=False)
async def ui_context(request: Request, response: Response, ctx: Ctx) -> dict[str, Any]:
    """WEB 화면의 부서 선택 메뉴 · 내 역할의 이름 · 워크플로우 권한 요약 · 입력칸 한도 · 올릴 수 있는 형식 · 캡처로 물을 수 있는지를 제공한다."""
    response.headers["Cache-Control"] = "private, no-store"
    active = ctx.principal_type == "user" and ctx.status == "ACTIVE"
    who = request_reader(request, ctx)
    manage = granted(who, request_policy(request, "document_permissions").rules)
    mine = request_features(request, ctx)
    roles = role_policy(request)
    can_change = active and await can_change_roles(
        getattr(request.app.state, "pool", None), ctx, roles, request_policy(request, "account_permissions")
    )
    return {
        "departments": dict(request_departments(request) or {}),
        "account_dept": ctx.dept_code if active else None,
        "role_name": roles.name_of(ctx.role) if active else None,
        "account_user_id": str(ctx.user_id) if active and ctx.user_id else None,
        "account_role": ctx.role.lower() if active and ctx.role else None,
        "session_idle_s": int(request.app.state.login_session_idle.total_seconds())
        if active and hasattr(request.app.state, "login_session_idle") else None,
        "authenticated": active,
        "workflow_capabilities": {**capabilities_for(upload_review_policy(request), who), "document_actions": [
            name for name in get_args(ManageAction) if permitted(manage, Action(name))],  # 한 문서라도 할 수 있는 관리 행위(메뉴)
            "features": [name for name in FEATURES if mine.may(name)],  # 관리 화면의 메뉴. 경로의 문(`require_feature`)과 같은 판정
            "can_open_review_tasks": any(job.rules for job in inbox_jobs(request, ctx)),  # 할 일 목록 메뉴
            "can_change_roles": can_change},  # 역할 바꾸기 메뉴
        "request_limits": request_policy(request, "request_limits").model_dump(include=UI_LIMITS),
        "upload_formats": request_policy(request, "upload_formats").model_dump(include={"allowed"}),
        "capture": {"available": active and capture_open(request), "max_bytes": request_policy(request, "capture").max_bytes},
    }


@router.post("/search/documents", summary="문서·용어 바로 찾기",
             responses=error_responses({401: "UNAUTHENTICATED: 세션이 틀리거나 만료됨(검색은 비로그인도 됨)", 413: None,
                                        403: CLOSED_403, 422: "VALIDATION_FAILED: 검색 입력 형식 또는 요청 스키마의 제한을 위반함",
                                        429: None, 500: None, 503: None}))
async def search_documents(body: SearchRequest, request: Request, ctx: Ctx) -> SearchResponse:
    """비로그인도 됨(PUBLIC 만, 약속서 00 2절)."""
    return await run_search(request, ctx, body, trace_id(request))


@router.post("/search/archive", summary="이전 자료 검색",
             responses=error_responses({401: "UNAUTHENTICATED: 유효한 임직원 계정 인증이 필요함",
                                        403: ACCOUNT_403,
                                        413: None, 422: None, 429: None, 500: None,
                                        503: "SERVICE_UNAVAILABLE: 요청자 정보·공용 호출 한도 또는 DB를 확인하지 못함"}))
async def search_archive(body: ArchiveSearchRequest, request: Request,
                         ctx: Annotated[AuthContext, Depends(require_trusted_active)]) -> ArchiveSearchResponse:
    tid = trace_id(request)
    await rate_limits.enforce(request, ctx, "archive", tid)
    body = body.model_copy(update={"query": without_pii(body.query, pii_policy(request), tid)})
    return await request.app.state.archive.search(
        ArchiveQuery(body, tid, tuning=request_policy(request, "search_tuning")),
        request_reader(request, ctx),
    )


@router.get("/ojt/questions", summary="OJT 추천 질문 보기",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: "UNAUTHENTICATED: 세션이 틀리거나 만료됨(비로그인은 200 공개 질문)",
                    403: CLOSED_403 + "(승인 전·거절은 200 공개 질문)",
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
             responses=error_responses({401: None, 403: ACCOUNT_403,
                                        413: None, 422: "VALIDATION_FAILED: 질문 입력 형식 또는 요청 스키마의 제한을 위반함",
                                        429: None, 500: None,
                                        503: "SERVICE_UNAVAILABLE: DB 장애 등으로 답할 수 없거나 답변 기록을 남기지 못함(답변 본문은 오지 않음)"}))
async def qa_answers(body: QARequest, request: Request, ctx: Active) -> QAResponse:
    """승인된 계정(ACTIVE)만(약속서 03B 1절)."""
    return await run_qa(request, ctx, body, trace_id(request))


@router.post("/feedback", summary="답변 신고 접수", status_code=201,
             responses=error_responses({
                 400: ("VALIDATION_FAILED: 신고 입력에 저장할 수 없는 개인정보가 있음(회사가 신고 입력을 보기로 했을 때만. 기본은 보지 않음)", FeedbackValidationError),
                 401: None, 403: ACCOUNT_403,
                 413: None, 422: None, 429: None, 500: None,
                 503: "SERVICE_UNAVAILABLE: DB 장애 또는 답변 기록과 잇지 못함(신고는 남지 않음, 다시 보내면 됨)"}))
async def post_feedback(body: FeedbackRequest, request: Request,
                        ctx: Annotated[AuthContext, Depends(require_feedback_user)]) -> FeedbackAccepted:
    tid = trace_id(request)
    await rate_limits.enforce(request, ctx, "feedback", tid)
    settings = feedback.FeedbackSettings(pii_policy(request), request_policy(request, "answer_record").mode)
    return await feedback.submit(request.app.state.pool, body, request_reader(request, ctx), tid, settings=settings)


@router.get("/documents/{doc_id}", summary="원문 보기",
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: "UNAUTHENTICATED: 세션이 틀리거나 만료됨(원문 보기는 비로그인도 됨)",
                    403: ("ACL_DENIED: 승인된 계정이 볼 수 없는 문서이고, 그 문서가 존재 공개 문서임 · " + CLOSED_403, AclDenied | AccountClosed),
                    404: "NOT_FOUND: 없는 문서·없는 판, 볼 수 없는 문서 중 존재 공개가 아닌 것, 비로그인·승인 전 계정이 볼 수 없는 문서, "
                         "볼 수 없는 이전 버전",
                    422: "VALIDATION_FAILED: doc_id·doc_version·chunk_id 모양이 틀리거나 서로 어긋남",
                    429: None, 500: None, 503: None}),
            })
async def get_document(request: Request, response: Response, ctx: Ctx, doc_id: DocIdPath,
                       doc_version: Annotated[PgText, Query(min_length=1, max_length=DOC_VERSION_MAX)] | None = None,
                       chunk_id: Annotated[PgText, Query(min_length=1, max_length=CHUNK_ID_MAX)] | None = None) -> DocumentResponse:
    """원문 보기(documents.md §6). 비로그인도 됨(볼 수 있는 문서만). 요청자마다 범위가 달라 캐시에 남기지 않음."""
    # 구형 이름 version_tag 는 별칭 없이 거부(백엔드 결정 2026-12-02, #55 리뷰): 모르는 쿼리로 무시하면 특정 판 요청이 현행 판 조회로 바뀜
    if "version_tag" in request.query_params:
        raise ApiError(422, "VALIDATION_FAILED", "query.version_tag: 쓰지 않는 이름입니다. doc_version 을 쓰세요.")
    s = request.app.state
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE
    tid = trace_id(request)
    await rate_limits.enforce(request, ctx, "document", tid)
    return await documents.view(s.engine, s.pool, request_display(request), doc_id, doc_version, chunk_id,
                                request_reader(request, ctx), tid, ip=client_ip(request))


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = _PRIVATE_NO_STORE


@router.get("/documents/{doc_id}/compare", summary="지난 판과 현행 판 비교",
            dependencies=[Depends(_no_store)],
            responses={
                200: {"headers": _PRIVATE_NO_STORE_HEADERS},
                **error_responses({
                    401: "UNAUTHENTICATED: 세션이 틀리거나 만료됨(비로그인도 됨)",
                    403: ("ACL_DENIED: 승인된 계정이 볼 수 없는 문서이고, 그 문서가 존재 공개 문서임 · " + CLOSED_403, AclDenied | AccountClosed),
                    404: "NOT_FOUND: 원문 보기에서 열 수 없는 문서·판, 반려되었거나 검수를 기다리는 판",
                    422: "VALIDATION_FAILED: doc_version 이 없거나 지금 현행인 판임",
                    429: None, 500: None, 503: None}),
            })
async def compare_document(request: Request, ctx: Ctx, doc_id: DocIdPath,
                           doc_version: Annotated[PgText, Query(min_length=1, max_length=DOC_VERSION_MAX)]) -> DocumentComparison:
    """고른 지난 판이 지금 현행 판과 달라진 줄. 원문 보기로 열 수 있는 판만 견줍니다."""
    tid = trace_id(request)
    await rate_limits.enforce(request, ctx, "document", tid)
    visit = documents.Visit(request.app.state.pool, request_reader(request, ctx), request_display(request), tid, client_ip(request), today_kst())
    return await compare(visit, doc_id, doc_version)
