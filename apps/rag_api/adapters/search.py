"""REST와 MCP에서 같은 검색과 D1 호출 한도를 사용합니다."""
from fastapi import Request

from rag_api.adapters.rest.deps import pii_policy
from rag_api.contracts.search import SearchRequest, SearchResponse
from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_api.search import service
from rag_api.settings.display import request_display
from rag_api.shared.question_pii import without_pii
from rag_shared import metrics
from rag_shared.auth_context import AuthContext
from rag_shared.errors import ApiError
from rag_shared.policy_settings import request_reader
from rag_shared.rate_limits import enforce


async def run_search(request: Request, ctx: AuthContext, body: SearchRequest, trace_id: str) -> SearchResponse:
    state = request.app.state
    await enforce(request, ctx, "search", trace_id)
    body = body.model_copy(update={"query": without_pii(body.query, pii_policy(request), trace_id)})
    try:
        with metrics.search():
            return await service.search_documents(state.engine, request_display(request), body, request_reader(request, ctx), trace_id)
    except IndexUnavailable as exc:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.") from exc
