"""REST와 MCP에서 같은 승인 사용자 QA 실행 경로를 사용합니다."""
from fastapi import Request

from rag_api.contracts.qa import QARequest, QAResponse
from rag_api.qa import service
from rag_api.settings.snapshot import request_departments, request_qa_departments
from rag_shared.audit import client_ip
from rag_shared.auth_context import AuthContext
from rag_shared.rate_limits import enforce


async def run_qa(request: Request, ctx: AuthContext, body: QARequest, trace_id: str) -> QAResponse:
    state = request.app.state
    await enforce(request, ctx, "qa", trace_id)
    return await service.answer(state.engine, state.llm, state.rules, request_departments(request),
                                request_qa_departments(request), body, ctx, trace_id, pool=state.pool, ip=client_ip(request))
