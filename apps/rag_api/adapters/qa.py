"""REST와 MCP에서 같은 승인 사용자 QA 실행 경로를 사용합니다."""
from fastapi import Request

from rag_api.adapters.rest.deps import pii_policy
from rag_api.contracts.qa import QARequest, QAResponse
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_api.qa import service, trail_store
from rag_api.qa.trail import AnswerTrail
from rag_api.rules.values import with_words
from rag_api.settings import models
from rag_api.settings.snapshot import request_departments, request_qa_departments
from rag_shared import metrics
from rag_shared.audit import client_ip
from rag_shared.auth_context import AuthContext, pin_settings_snapshot
from rag_shared.errors import ApiError
from rag_shared.policy_settings import request_policy, request_reader
from rag_shared.rate_limits import enforce


async def run_qa(request: Request, ctx: AuthContext, body: QARequest, trace_id: str) -> QAResponse:
    state = request.app.state
    await enforce(request, ctx, "qa", trace_id)
    snapshot = pin_settings_snapshot(request)
    settings = service.QASettings(
        departments=request_departments(request), qa_departments=request_qa_departments(request), pii_policy=pii_policy(request),
        max_question_chars=request_policy(request, "request_limits").qa_question_max_chars,
        history=request_policy(request, "qa_history"), review_cycle=request_policy(request, "document_review_cycle"),
        evidence=request_policy(request, "answer_evidence"), texts=request_policy(request, "answer_texts"),
        tuning=request_policy(request, "search_tuning"), conflicts=request_policy(request, "document_conflicts"), ranker=models.ranker(state, snapshot, "champion"))
    trail = AnswerTrail()
    asked = trail_store.Asked(ctx.user_id, client_ip(request), request_policy(request, "answer_record").mode, snapshot,
                              models.ranker(state, snapshot, "shadow"))
    response = None
    try:
        response = await service.answer(state.engine, state.llm, with_words(state.rules, request_policy(request, "question_words")), settings, body, request_reader(request, ctx), trace_id,
                                        pool=state.pool, ip=asked.ip, trail=trail)
    except IndexUnavailable as exc:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.") from exc
    finally:  # 예외로 끝나도: 근거가 이미 LLM 으로 나갔을 수 있음
        trail.finish(trace_id, response)
        trail_store.save_later(state, trail, asked)
        llm_error = trail.llm_error if trail.llm != "none" else None  # LLM 을 두지 않은 회사의 대체 응답은 장애가 아님(qa.md 6절)
        metrics.answer_finished(trail.ms["total"] / 1000, response and response.result, llm_error)
    return response
