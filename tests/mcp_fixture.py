"""Synthetic credentials and raw MCP messages for tests only."""
from datetime import UTC, datetime
from uuid import UUID

import httpx
from fastapi import HTTPException
from mcp_types import CLIENT_CAPABILITIES_META_KEY, CLIENT_INFO_META_KEY, PROTOCOL_VERSION_META_KEY

from rag_shared.auth_context import AuthContext, pinned_active_pack, unauthenticated
from rag_shared.errors import ApiError

URL = "/internal/mcp"
VERSION = "2026-07-28"
TOOL = "search_documents_v1"
QA_TOOL = "qa_answer_v1"
SYSTEM = {"Authorization": "Bearer synthetic-system"}
SYSTEM_ALT = {"Authorization": "Bearer synthetic-system-alt"}
FIN, HR = UUID(int=2001), UUID(int=2002)
NOW = datetime(2026, 12, 5, tzinfo=UTC)


async def authenticate(request):
    if request.headers.getlist("Authorization") not in ([SYSTEM["Authorization"]], [SYSTEM_ALT["Authorization"]]):
        raise unauthenticated()
    token = request.headers.get("X-User-Token")
    base = {"active_pack": pinned_active_pack(request), "snapshot_at": NOW}
    if token == "system-result" or token is None and not request.headers.get("X-Fixture-User-Result"):
        return AuthContext(principal_type="system", **base)
    if token == "inactive":
        raise ApiError(403, "ACCOUNT_INACTIVE", "중지된 계정입니다.")
    if token == "provider-down":
        raise RuntimeError("synthetic auth diagnostic must stay private")
    if token == "provider-connect":  # 연결 오류지만 OSError 가 아님
        raise httpx.ConnectError("synthetic auth diagnostic must stay private")
    if token == "provider-http-401":  # FastAPI 인증 도구(HTTPBearer 등)가 내는 모양
        raise HTTPException(401, "Not authenticated")
    if token not in {None, "fin", "fin-manager", "hr", "pending", "revision", "rejected", "bad-pack", "missing-id"}:
        raise unauthenticated()
    if token == "bad-pack":
        base["active_pack"] = "wrong-pack"
    return AuthContext(
        principal_type="user", user_id=None if token == "missing-id" else HR if token == "hr" else FIN,
        status={"pending": "PENDING", "revision": "REVISION_REQ", "rejected": "REJECTED"}.get(token, "ACTIVE"),
        role="DEPT_MANAGER" if token == "fin-manager" else "EMPLOYEE", dept_code="HR" if token == "hr" else "FIN", **base,
    )


def wire(method="tools/call", *, arguments=None, token=None, tool=TOOL):
    params = {"_meta": {PROTOCOL_VERSION_META_KEY: VERSION, CLIENT_CAPABILITIES_META_KEY: {},
                        CLIENT_INFO_META_KEY: {"name": "test", "version": "1"}}}
    headers = {**SYSTEM, "MCP-Protocol-Version": VERSION, "Mcp-Method": method, "Accept": "application/json",
               "Content-Type": "application/json"}
    if method == "tools/call":
        params.update(name=tool, arguments={} if arguments is None else arguments)
        headers["Mcp-Name"] = tool
    if token is not None:
        headers["X-User-Token"] = token
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers
