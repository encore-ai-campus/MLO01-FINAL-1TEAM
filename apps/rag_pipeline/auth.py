"""Resolve a browser session through APP01 over verified TLS."""
import logging
import re
from datetime import UTC, datetime
from uuid import UUID

from fastapi import Request
import httpx
from pydantic import BaseModel, ValidationError

from rag_pipeline.config import DEFAULT_AUTH_TIMEOUT_S
from rag_pipeline.ingestion import JOB_PATHS
from rag_pipeline.server_check import APP
from rag_shared import metrics
from rag_shared.account_state import CLOSED, closed
from rag_shared.auth_context import AuthContext, LOCAL_SESSION_COOKIE, get_auth_context, pinned_active_pack, unauthenticated
from rag_shared.engine_health import refuse_5xx
from rag_shared.errors import ApiError
from rag_shared.internal_http import https_origin, internal_https_client
from rag_shared.server_state import ServerStates

log = logging.getLogger(__name__)
AUTH_TIMEOUT_S = DEFAULT_AUTH_TIMEOUT_S


class AppAccount(BaseModel):
    user_id: UUID
    role: str
    dept_code: str | None
    extra_depts: list[str]


def app_session_client(app_origin: str, ca_file: str, *, timeout: float = AUTH_TIMEOUT_S) -> httpx.AsyncClient:
    return internal_https_client(app_origin, ca_file, setting="PIPE_AUTH_APP_ORIGIN", timeout=timeout)


async def ask_app(client: httpx.AsyncClient) -> None:
    """APP 이 답하는지. 쿠키가 없어 401 이 옴: APP 앞단이 이 앱에 연 주소는 이것뿐."""
    refuse_5xx(await client.get("/api/v1/auth/me", headers={metrics.CHECK: "1"}))


def unavailable(code: str) -> ApiError:
    log.warning("APP 에서 로그인을 확인하지 못함: %s", code, extra={"event": "auth.unavailable", "code": code})
    return ApiError(503, "SERVICE_UNAVAILABLE", "인증 서비스를 확인할 수 없습니다.")


def _closed_code(response: httpx.Response) -> str | None:
    """APP 이 계정 때문에 막은 것인지. 다른 403 은 확인하지 못한 것으로 봄."""
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return code if code in CLOSED else None


async def pipeline_auth_context(request: Request) -> AuthContext:
    client = getattr(request.app.state, "app_session_client", None)
    if client is None:
        return await get_auth_context(request)
    token = request.cookies.get(LOCAL_SESSION_COOKIE)
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise unauthenticated()
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if request.headers.get("Origin") != request.app.state.auth_public_origin:
            raise ApiError(403, "INVALID_ORIGIN", "요청을 확인할 수 없습니다.")
    states = getattr(request.app.state, "servers", None) or ServerStates()
    if not states.alive(APP):
        raise unavailable("DOWN")
    headers = {"Cookie": f"{LOCAL_SESSION_COOKIE}={token}"}
    # Polls and event-stream reconnects are not user activity. Decide from
    # the matched PIPE route, never from a caller-supplied session header.
    if request.method == "GET" and getattr(request.scope.get("route"), "path", None) in JOB_PATHS:
        headers["X-Upmutok-Session"] = "observe"
    try:
        response = await client.get("/api/v1/auth/me", headers=headers)
    except httpx.RequestError as e:
        states.suspect(APP)
        raise unavailable(type(e).__name__) from None
    if response.status_code == 401:
        raise unauthenticated()
    if response.status_code == 403 and (code := _closed_code(response)):
        raise closed(code)
    if response.status_code != 200:
        if response.status_code >= 500:
            states.suspect(APP)
        raise unavailable(f"HTTP_{response.status_code}")
    try:
        account = AppAccount.model_validate_json(response.content)
        return AuthContext(principal_type="user", user_id=account.user_id, status="ACTIVE",
                           role=account.role.upper(), dept_code=account.dept_code,
                           extra_depts=account.extra_depts, active_pack=pinned_active_pack(request),
                           snapshot_at=datetime.now(UTC))
    except ValidationError:
        raise unavailable("INVALID_BODY") from None
