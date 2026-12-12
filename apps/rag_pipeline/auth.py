"""Resolve a browser session through APP01 over verified TLS."""
from datetime import UTC, datetime
import re
import ssl
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Request
import httpx
from pydantic import BaseModel, ValidationError

from rag_shared.auth_context import AuthContext, LOCAL_SESSION_COOKIE, get_auth_context, unauthenticated
from rag_shared.errors import ApiError


class AppAccount(BaseModel):
    user_id: UUID
    role: str
    dept_code: str | None
    extra_depts: list[str]


def https_origin(value: str, setting: str) -> str:
    try:
        url = urlsplit(value)
        url.port
        valid = (url.scheme == "https" and url.hostname and url.username is None
                 and url.path in ("", "/") and not url.query and not url.fragment
                 and value.rstrip("/") == f"https://{url.netloc}"
                 and not any(char.isspace() or char == "\\" for char in value))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{setting} must be an HTTPS origin")
    return f"https://{url.netloc}"


def app_session_client(app_origin: str, ca_file: str) -> httpx.AsyncClient:
    origin = https_origin(app_origin, "PIPE_AUTH_APP_ORIGIN")
    return httpx.AsyncClient(base_url=origin, verify=ssl.create_default_context(cafile=ca_file),
                             timeout=3.0, follow_redirects=False, trust_env=False)


def unavailable() -> ApiError:
    return ApiError(503, "SERVICE_UNAVAILABLE", "인증 서비스를 확인할 수 없습니다.")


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
    try:
        response = await client.get("/api/v1/auth/me", headers={"Cookie": f"{LOCAL_SESSION_COOKIE}={token}"})
    except httpx.RequestError:
        raise unavailable() from None
    if response.status_code == 401:
        raise unauthenticated()
    if response.status_code != 200:
        raise unavailable()
    try:
        account = AppAccount.model_validate_json(response.content)
        return AuthContext(principal_type="user", user_id=account.user_id, status="ACTIVE",
                           role=account.role.upper(), dept_code=account.dept_code,
                           extra_depts=account.extra_depts, active_pack=request.app.state.active_pack,
                           snapshot_at=datetime.now(UTC))
    except ValidationError:
        raise unavailable() from None
