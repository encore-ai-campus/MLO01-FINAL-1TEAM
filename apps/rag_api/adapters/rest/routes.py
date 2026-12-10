"""REST 라우트(약속서 03A·03B·03D): 문서 검색·AI 답변·원문 보기. 판정·데이터 접근은 기능 모듈이 함(adapters.md).
요청자 정보는 `context.get_auth_context`(기본 비로그인)로 받고, 인증 모듈이 그 함수를 바꿔 끼웁니다(인증 경계 2절)."""
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from rag_api.auth import context
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, PgText, trace_id
from rag_api.contracts.documents import AclDenied, DocumentResponse
from rag_api.contracts.qa import QARequest, QAResponse
from rag_api.contracts.search import SearchRequest, SearchResponse
from rag_api.documents import service as documents
from rag_api.qa import service as qa
from rag_api.search import service as search
from rag_shared.limit_settings import request_limit
from rag_shared.rate_limits import enforce
from rag_shared.audit import client_ip
from rag_shared.errors import error_responses

router = APIRouter(prefix="/api/v1")
Ctx = Annotated[AuthContext, Depends(context.get_auth_context)]
Active = Annotated[AuthContext, Depends(context.require_active)]  # 승인된 계정만. 본문 검증보다 먼저 401·403


@router.get("/ui/context", include_in_schema=False)
async def ui_context(request: Request, response: Response, ctx: Ctx) -> dict[str, dict[str, str] | str | bool | None]:
    """WEB 화면의 부서 선택 메뉴에 필요한 정보만 제공한다."""
    response.headers["Cache-Control"] = "private, no-store"
    active = ctx.principal_type == "user" and ctx.status == "ACTIVE"
    return {"departments": request.app.state.departments, "account_dept": ctx.dept_code if active else None,
            "authenticated": active}


@router.post("/search/documents", summary="문서·용어 바로 찾기",
             responses=error_responses({401: "UNAUTHENTICATED: 토큰이 틀리거나 만료·위조됨(검색은 비로그인도 됨)", 413: None,
                                        422: "VALIDATION_FAILED: 검색 입력 형식 또는 요청 스키마의 제한을 위반함",
                                        429: None, 500: None, 503: None}))
async def search_documents(body: SearchRequest, request: Request, ctx: Ctx) -> SearchResponse:
    """비로그인도 됨(PUBLIC 만, 약속서 00 2절)."""
    s = request.app.state
    tid = trace_id(request)
    await enforce(request, ctx, "search", tid)
    return await search.search_documents(s.engine, s.departments, s.rules, body, ctx, tid)


@router.post("/qa/answers", summary="AI OJT 답변 받기",
             responses=error_responses({401: None, 403: "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · "
                                                     "ACCOUNT_INACTIVE: 막힌 계정",
                                        413: None, 422: "VALIDATION_FAILED: 질문 입력 형식 또는 요청 스키마의 제한을 위반함",
                                        429: None, 500: None, 503: None}))
async def qa_answers(body: QARequest, request: Request, ctx: Active) -> QAResponse:
    """승인된 계정(ACTIVE)만(약속서 03B 1절)."""
    s = request.app.state
    tid = trace_id(request)
    await enforce(request, ctx, "qa", tid)
    return await qa.answer(s.engine, s.llm, s.rules, s.departments, s.qa_departments, body, ctx, tid,
                           pool=s.pool, ip=client_ip(request))


@router.get("/documents/{doc_id}", summary="원문 보기",
            responses=error_responses({
                401: "UNAUTHENTICATED: 토큰이 틀리거나 만료·위조됨(원문 보기는 비로그인도 됨)",
                403: ("ACL_DENIED: 승인된 계정이 볼 수 없는 문서이고, 그 문서가 존재 공개 문서임", AclDenied),
                404: "NOT_FOUND: 없는 문서·없는 판, 볼 수 없는 문서 중 존재 공개가 아닌 것, 비로그인·승인 전 계정이 볼 수 없는 문서, "
                     "볼 수 없는 이전 버전",
                422: "VALIDATION_FAILED: doc_id·doc_version·chunk_id 모양이 틀리거나 서로 어긋남",
                429: None, 500: None, 503: None}))
async def get_document(request: Request, response: Response, ctx: Ctx, doc_id: Annotated[PgText, Path(min_length=1, max_length=request_limit("doc_id_max_chars"))],
                       doc_version: Annotated[PgText, Query(min_length=1, max_length=request_limit("doc_version_max_chars"))] | None = None,
                       chunk_id: Annotated[PgText, Query(min_length=1, max_length=request_limit("chunk_id_max_chars"))] | None = None) -> DocumentResponse:
    """원문 보기(documents.md §6). 비로그인도 됨(볼 수 있는 문서만). 요청자마다 범위가 달라 캐시에 남기지 않음."""
    # 구형 이름 version_tag 는 별칭 없이 거부(백엔드 결정 2026-12-02, #55 리뷰): 모르는 쿼리로 무시하면 특정 판 요청이 현행 판 조회로 바뀜
    if "version_tag" in request.query_params:
        raise ApiError(422, "VALIDATION_FAILED", "query.version_tag: 쓰지 않는 이름입니다. doc_version 을 쓰세요.")
    s = request.app.state
    response.headers["Cache-Control"] = "private, no-store"
    tid = trace_id(request)
    await enforce(request, ctx, "document", tid)
    return await documents.view(s.engine, s.pool, s.departments, s.rules, doc_id, doc_version, chunk_id, ctx, tid,
                                ip=client_ip(request))
