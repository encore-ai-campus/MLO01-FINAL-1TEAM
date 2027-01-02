"""The WEB process talks to APP and PIPE exclusively through their HTTP APIs."""
import asyncio
import json
import logging
import re
import ssl
from dataclasses import dataclass
from http.cookiejar import CookieJar
from ipaddress import ip_address
from time import monotonic

import httpx
from fastapi import Request

SESSION_COOKIE = "__Host-upmutok_session"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
TRACE_ID = re.compile(r"[a-zA-Z0-9_-]{1,80}")
log = logging.getLogger("uvicorn.error")


@dataclass
class ApiFailure(Exception):
    http_status: int
    code: str
    message: str
    trace_id: str = ""
    extra: dict | None = None


class NoStoredCookies(CookieJar):
    def set_cookie(self, cookie):
        # A pooled client serves many users. A response must never establish
        # a session for a different browser request.
        return None


def make_client(base_url: str, transport=None, ca_file=None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url, transport=transport, trust_env=False,
        verify=ssl.create_default_context(cafile=ca_file) if ca_file else True,
        follow_redirects=False, cookies=NoStoredCookies(),
        timeout=httpx.Timeout(90.0, connect=3.0, pool=3.0),
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
    )


def invalid_response():
    return ApiFailure(502, "INVALID_UPSTREAM_RESPONSE", "서버 응답을 확인할 수 없습니다. 잠시 뒤 다시 시도해 주세요.")


def _forward_headers(request: Request, client: httpx.AsyncClient, *, origin=None, anonymous: bool = False) -> dict[str, str]:
    headers = {"Accept": "application/json", "X-Request-ID": request.state.request_id}
    if client.base_url.scheme == "https":
        if origin is not None:
            headers["Origin"] = origin
            # Uvicorn resolves the peer through WEB's trusted proxy policy.
            try:
                headers["X-Forwarded-For"] = str(ip_address(request.client.host if request.client else None))
            except ValueError:
                raise ApiFailure(400, "INVALID_CLIENT_IP", "요청한 연결을 확인할 수 없습니다.") from None
        if not anonymous:
            authorization = request.headers.get("Authorization", "")
            if authorization.startswith("Bearer "):
                headers["Authorization"] = authorization
            session = request.cookies.get(SESSION_COOKIE)
            if session and re.fullmatch(r"[A-Za-z0-9._~-]{1,2048}", session):
                headers["Cookie"] = f"{SESSION_COOKIE}={session}"
    return headers


async def _call_client(
    request: Request,
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    deadline=95,
    success_status: int | tuple[int, ...] = 200,
    origin=None,
    anonymous: bool = False,
    pack_grant: str | None = None,
    **kwargs,
) -> dict:
    headers = _forward_headers(request, client, origin=origin, anonymous=anonymous)
    if pack_grant is not None:
        if (method != "PUT" or path != "/admin/v1/packs/active" or client.base_url.scheme != "https"
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", pack_grant)):
            raise invalid_response()
        headers["X-Pack-Reauth"] = pack_grant
    expected = (success_status,) if isinstance(success_status, int) else tuple(success_status)

    # Limit observation to the GETs needed by probes and progress views.
    route_name = getattr(request.scope.get("route"), "name", "")
    if (method == "GET" and route_name in ("ui-doc-job-status", "ui-admin-pack-status", "ready")
            and path in ("/api/v1/auth/me", "/api/v1/ui/context", "/admin/v1/packs")):
        headers["X-Upmutok-Session"] = "observe"

    if route_name == "ui-account-api" and method == "POST":
        headers["Content-Type"] = "application/json"
    status = None
    trace = None
    started = monotonic()
    try:
        async with asyncio.timeout(deadline), client.stream(
            method, path, headers=headers, **kwargs,
        ) as response:
            status = response.status_code
            if status == 204 and 204 in expected:
                return {}
            if response.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
                raise invalid_response()
            data = bytearray()
            async for part in response.aiter_bytes():
                if len(data) + len(part) > MAX_RESPONSE_BYTES:
                    raise invalid_response()
                data.extend(part)
            payload = json.loads(data)
            if isinstance(payload, dict):
                error = payload.get("error")
                trace = error.get("trace_id") if isinstance(error, dict) else payload.get("trace_id")
    except (TimeoutError, httpx.TimeoutException):
        raise ApiFailure(504, "API_TIMEOUT", "응답 시간이 초과되었습니다. 잠시 뒤 다시 시도해 주세요.") from None
    except (httpx.RequestError, httpx.InvalidURL):
        raise ApiFailure(503, "API_UNAVAILABLE", "서버에 연결할 수 없습니다. 잠시 뒤 다시 시도해 주세요.") from None
    except (ValueError, RecursionError):
        raise invalid_response() from None
    finally:
        safe_trace = trace if isinstance(trace, str) and TRACE_ID.fullmatch(trace) else "-"
        route = request.scope.get("route")
        log.info("web_upstream route=%s status=%s duration_ms=%.1f request_id=%s app_trace_id=%s",
                 getattr(route, "name", "-"), status or "-", (monotonic() - started) * 1000,
                 request.state.request_id, safe_trace)

    if not isinstance(payload, dict):
        raise invalid_response()
    if status in expected:
        return payload
    error = payload.get("error")
    if not 400 <= status <= 599 or not isinstance(error, dict):
        raise invalid_response()
    code, message, trace = (error.get(key) for key in ("code", "message", "trace_id"))
    if not all(isinstance(value, str) for value in (code, message, trace)):
        raise invalid_response()
    if status >= 500:
        message = "서버에서 요청을 처리하지 못했습니다. 잠시 뒤 다시 시도해 주세요."
    extra = {key: error[key] for key in ("dept_name", "text", "field") if isinstance(error.get(key), str)}
    if isinstance(error.get("issues"), list):
        extra["issues"] = [str(item) for item in error["issues"][:10]]
    raise ApiFailure(status, code, message, trace if TRACE_ID.fullmatch(trace) else "", extra)


async def call(request: Request, method: str, path: str, *, deadline=95, success_status: int | tuple[int, ...] = 200,
               origin=None, anonymous: bool = False, **kwargs) -> dict:
    return await _call_client(request, request.app.state.api, method, path,
                              deadline=deadline, success_status=success_status, origin=origin,
                              anonymous=anonymous, **kwargs)


async def call_pipe(request: Request, method: str, path: str, *, deadline=95, success_status: int | tuple[int, ...] = 200,
                    origin=None, **kwargs) -> dict:
    client = request.app.state.pipe_api
    if client is None:
        raise ApiFailure(503, "PIPE_UNAVAILABLE", "문서 등록 연결이 준비되지 않았습니다.")
    return await _call_client(request, client, method, path,
                              deadline=deadline, success_status=success_status, origin=origin, **kwargs)
