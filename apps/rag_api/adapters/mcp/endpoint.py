"""APP 로컬 MCP 접점. 인증 제공자가 명시적으로 연결된 경우에만 불러옵니다."""
import json
import logging
from contextlib import asynccontextmanager
from ipaddress import ip_address
from sys import maxsize

from fastapi import FastAPI, Request
from mcp import MCPError, types
from mcp.server import Server, ServerRequestContext
from mcp.server.streamable_http_manager import RequestBodyLimitMiddleware, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, TypeAdapter, ValidationError
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from rag_api.adapters.qa import run_qa
from rag_api.adapters.search import run_search
from rag_api.contracts.common import trace_id
from rag_api.contracts.qa import QARequest, QAResponse
from rag_api.contracts.search import SearchRequest, SearchResponse
from rag_shared.auth_context import AuthResolver, require_active, resolve_auth_context, unauthenticated
from rag_shared.errors import DB_UNAVAILABLE, ApiError
from rag_shared.policy_settings import request_policy
from rag_shared.policy_settings.request_limits import BODY_MAX
from rag_shared.request_limits import limits_scope

log = logging.getLogger(__name__)
PROTOCOL = "2026-07-28"
SEARCH_TOOL = "search_documents_v1"
QA_TOOL = "qa_answer_v1"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def _result(value: dict, *, failed: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(value, ensure_ascii=False, separators=(",", ":")))],
        structured_content=None if failed else value,
        is_error=failed,
    )


def _tool_error(tid: str, code: str, message: str, **fields) -> types.CallToolResult:
    return _result({"error": {"code": code, "message": message, "trace_id": tid, **fields}}, failed=True)


def _arguments[Body: BaseModel](model: type[Body], params: types.CallToolRequestParams, message: str) -> Body:
    try:
        return model.model_validate(params.arguments or {})
    except ValidationError:
        raise ApiError(422, "VALIDATION_FAILED", message) from None


async def _run_tool(request: Request, params: types.CallToolRequestParams, tid: str) -> BaseModel:
    actor = request.state.mcp_auth
    if params.name == QA_TOOL:
        await require_active(actor)
        qa_body = _arguments(QARequest, params, "질문 입력 형식 또는 요청 스키마의 제한을 위반했습니다.")
        return await run_qa(request, actor, qa_body, tid)
    search_body = _arguments(SearchRequest, params, "검색 입력 형식 또는 요청 스키마의 제한을 위반했습니다.")
    return await run_search(request, actor, search_body, tid)


async def _call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
    if params.name not in (SEARCH_TOOL, QA_TOOL):
        raise MCPError(types.ErrorData(code=types.INVALID_PARAMS, message="Unknown tool"))
    request = ctx.request
    tid = trace_id(request)
    operation = "QA" if params.name == QA_TOOL else "검색"
    try:
        # SDK 는 도구를 다른 작업에서 부를 수 있어 미들웨어가 연 범위에 기대지 않고 이 요청의 판으로 다시 엶
        with limits_scope(request_policy(request, "request_limits")):
            response = await _run_tool(request, params, tid)
        return _result(response.model_dump(mode="json"))
    except ApiError as exc:
        retry = {"retry_after": int(exc.headers["Retry-After"])} if exc.code == "RATE_LIMITED" and exc.headers else {}
        return _tool_error(tid, exc.code, exc.message, **retry)
    except DB_UNAVAILABLE as exc:
        log.warning("MCP %s DB 연결 실패", operation, extra={"trace_id": tid, "code": type(exc).__name__})
        return _tool_error(tid, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.")
    except Exception as exc:
        log.error("MCP %s 실패", operation, extra={"trace_id": tid, "code": type(exc).__name__})
        return _tool_error(tid, "INTERNAL_ERROR", "서버 오류입니다. trace_id 와 함께 문의해 주세요.")


class _Endpoint:
    def __init__(self, resolver: AuthResolver):
        self.resolver = resolver
        self.manager: StreamableHTTPSessionManager | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The auth callback sees headers and APP state without the SDK's body channel.
        request = Request(scope)
        if request.method != "POST":
            raise ApiError(405, "VALIDATION_FAILED", "POST 요청만 지원합니다.", headers={"Allow": "POST"})
        try:
            loopback = request.client is not None and ip_address(request.client.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ApiError(403, "FORBIDDEN", "로컬 MCP 요청만 허용합니다.")
        users = request.headers.getlist("X-User-Token")
        if len(users) > 1 or (users and not users[0].strip()):
            raise unauthenticated()
        actor = await resolve_auth_context(request, self.resolver)  # 일반 예외는 503 · 원인 로그(REST 와 같음)
        if actor.principal_type != ("user" if users else "system"):
            raise unauthenticated()
        versions = request.headers.getlist("MCP-Protocol-Version")
        if versions != [PROTOCOL]:
            if len(versions) == 1:
                data = types.UnsupportedProtocolVersionErrorData(requested=versions[0], supported=[PROTOCOL])
                error = types.ErrorData(code=types.UNSUPPORTED_PROTOCOL_VERSION, message="Unsupported protocol version",
                                        data=data.model_dump(mode="json"))
            else:
                message = "Missing MCP-Protocol-Version header" if not versions else "Duplicate MCP-Protocol-Version header"
                error = types.ErrorData(code=types.HEADER_MISMATCH, message=message)
            envelope = types.JSONRPCError(jsonrpc="2.0", id=None, error=error)
            # The 2026-07-28 envelope omits the ID on transport rejections before reading the body.
            response = JSONResponse(envelope.model_dump(mode="json", exclude_none=True), status_code=400,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, request.receive, send)
            return
        if self.manager is None:
            raise ApiError(503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.")
        request.state.mcp_auth = actor

        async def no_store(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        # Pass the parent APP scope directly. The SDK request inherits its app and request state.
        # The SDK's own limiter keeps its 413 shape; the size is this request's pinned company limit.
        limited = RequestBodyLimitMiddleware(self.manager.handle_request, request_policy(request, "request_limits").max_body_bytes)
        await limited(scope, receive, no_store)


def install_mcp(app: FastAPI, resolver: AuthResolver) -> None:
    endpoint = _Endpoint(resolver)
    tools = [
        types.Tool(name=SEARCH_TOOL, description="문서·용어 바로 찾기",
                   input_schema=SearchRequest.model_json_schema(), output_schema=SearchResponse.model_json_schema()),
        types.Tool(name=QA_TOOL, description="AI OJT 답변 받기",
                   input_schema=QARequest.model_json_schema(),
                   output_schema={
                       "type": "object", "required": ["result"], **TypeAdapter(QAResponse).json_schema(mode="serialization"),
                   }),
    ]

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=tools)

    server = Server("rag_api", version="1", on_list_tools=list_tools, on_call_tool=_call_tool)
    loopback_addresses = [value for host in LOOPBACK_HOSTS for value in (host, f"{host}:*")]
    security = TransportSecuritySettings(
        allowed_hosts=loopback_addresses,
        allowed_origins=[f"http://{address}" for address in loopback_addresses],
    )
    # Starlette's route limit overrides the enclosing APP limit so the SDK can reject
    # both forms of oversized request after authentication. The manager is built once at startup, so it only gets
    # the ceiling of the setting; _Endpoint applies the current value per request.
    app.router.routes.append(Route("/internal/mcp", endpoint=endpoint, max_body_size=maxsize))
    app_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(parent):
        manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True,
                                               security_settings=security, max_request_body_size=BODY_MAX)
        async with app_lifespan(parent) as state, manager.run():
            endpoint.manager = manager
            try:
                yield state
            finally:
                endpoint.manager = None

    app.router.lifespan_context = lifespan
