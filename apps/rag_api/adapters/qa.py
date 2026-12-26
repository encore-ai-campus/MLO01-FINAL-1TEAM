"""REST와 MCP에서 같은 승인 사용자 QA 실행 경로를 사용합니다."""
from fastapi import Request

from rag_api.adapters.rest.deps import pii_block
from rag_api.contracts.qa import QARequest, QAResponse
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_api.qa import service, trail_store
from rag_api.qa.trail import AnswerTrail
from rag_api.settings.snapshot import request_departments, request_qa_departments
from rag_shared.audit import client_ip
from rag_shared.auth_context import AuthContext, pin_settings_snapshot
from rag_shared.errors import ApiError
from rag_shared.policy_settings import request_policy
from rag_shared.rate_limits import enforce


async def run_qa(request: Request, ctx: AuthContext, body: QARequest, trace_id: str) -> QAResponse:
    state = request.app.state
    await enforce(request, ctx, "qa", trace_id)
    settings = service.QASettings(
        departments=request_departments(request), qa_departments=request_qa_departments(request), pii_block=pii_block(request),
        max_question_chars=request_policy(request, "request_limits").qa_question_max_chars,
        history=request_policy(request, "qa_history"), review_cycle=request_policy(request, "document_review_cycle"))
    trail, reader = AnswerTrail(), trail_store.Reader(ctx.user_id, client_ip(request))
    # 처리하는 동안 설정이 바뀌어도 이 답변은 시작할 때의 값으로 남김
    mode, snapshot = request_policy(request, "answer_record").mode, pin_settings_snapshot(request)
    try:
        response = await service.answer(state.engine, state.llm, state.rules, settings, body, ctx, trace_id,
                                        pool=state.pool, ip=reader.ip, trail=trail)
    except IndexUnavailable as exc:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.") from exc
    trail.finish(response)
    trail_store.save_later(state, trail, reader, mode, snapshot)
    return response
