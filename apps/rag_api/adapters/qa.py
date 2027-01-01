"""REST와 MCP에서 같은 승인 사용자 QA 실행 경로를 사용합니다."""
import time

from fastapi import Request

from rag_api.adapters.rest.deps import pii_policy
from rag_api.contracts.qa import QARequest, QAResponse
from rag_api.documents.service import audit_later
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
                                        trail=trail)
    except IndexUnavailable as exc:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.") from exc
    finally:  # 예외로 끝나도: 근거가 이미 LLM 으로 나갔을 수 있음
        saved = False
        try:
            trail.finish(trace_id, response)
            saved = await trail_store.save(state, trail, asked)
        finally:  # 저장이 실패하거나 끊겨도
            _audit_denials(state.pool, trail, asked, trace_id)
            _count(trail, response if saved else None)
    if not saved:  # `finally` 뒤라 위의 예외를 가리지 않음
        raise ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.")
    return response


def _count(trail: AnswerTrail, answered: QAResponse | None) -> None:
    """`answered` 는 내보내는 답변. 기록을 못 써 503 이 되면 답하지 않은 것이라 None. LLM 의 실패는 그때도 셈(LLM 을 살피는 수라서).
    시간은 사용자가 기다린 만큼이라 기록을 저장한 시간까지 듦. 답변 기록의 `ms.total` 은 답을 만든 시간."""
    llm_error = trail.llm_error if trail.llm != "none" else None  # LLM 을 두지 않은 회사의 대체 응답은 장애가 아님(qa.md 6절)
    metrics.answer_finished(time.monotonic() - trail.started, answered and answered.result, llm_error)


def _audit_denials(pool, trail: AnswerTrail, asked: trail_store.Asked, trace_id: str) -> None:
    """저장이 끝난 뒤에 부름: 저장과 겹치면 저장이 늦어져 볼 수 없는 문서가 있다는 것이 응답 시간으로 드러남."""
    for detail in trail.denied:
        audit_later(pool, trace_id, asked.user_id, detail, asked.ip)
