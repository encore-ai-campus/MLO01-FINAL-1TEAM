"""Consumer-only candidate for the existing setup screen. Not installed by default."""
import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .login import COOKIE
from .reviewed_enrollment import EnrollmentBlocked, consume
from .routes import same_origin
from rag_shared.errors import ApiError

PREFIX = "/api/v1/auth/applications/password-setup"
PRIVATE = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


def _fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def consumer(pool, controls):
    """Only for an independently authorized LOCAL installation.

    Do not mount alongside the legacy link consumer or account writes. No
    registration, issue, reissue or staff operations are reachable here.
    """
    router = APIRouter(prefix=PREFIX, include_in_schema=False)

    async def handle(request, complete):
        state = request.app.state
        if (pool is None or controls is None or not getattr(state, "login_origin", None)
                or getattr(state, "account_writes_enabled", False)
                or getattr(state, "login_service", None) is None):
            raise ApiError(503, "AUTH_UNAVAILABLE", "최초 설정 서비스를 확인할 수 없습니다.")
        same_origin(request)
        if (request.headers.get("origin") != state.login_origin or request.query_params
                or request.headers.get("authorization") or request.cookies.get(COOKIE)):
            raise ApiError(403, "FORBIDDEN", "설정 화면에서 다시 시도해 주세요.")
        invalid = JSONResponse({"status": "invalid"}, headers=PRIVATE)
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return invalid
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                return invalid
            body.extend(chunk)
        try:
            fields = json.loads(body.decode(), object_pairs_hook=_fields)
            expected = {"token", "password", "confirmation"} if complete else {"token"}
            if type(fields) is not dict or fields.keys() != expected:
                return invalid
            for v in fields.values():
                if type(v) is not str or not v:
                    return invalid
                v.encode()
        except (ValueError, RecursionError):
            return invalid
        try:
            async with pool.acquire() as conn:
                if not request.client or not await conn.fetchval(
                    "SELECT upmutok_accounts.setup_limit($1::text::inet)", request.client.host
                ):
                    raise ApiError(429, "RATE_LIMITED", "잠시 후 다시 시도해 주세요.")
                secret = fields.pop("token")
                result = None
                if getattr(state, "direct_hires", None):
                    from .hires import consume_hire
                    result = await consume_hire(conn, controls, secret, **fields)
                if result is None:
                    result = await consume(conn, controls, secret, **fields)
                return JSONResponse(result, headers=PRIVATE)
        except EnrollmentBlocked:
            return invalid
        except ApiError:
            raise
        except Exception:
            raise ApiError(503, "AUTH_UNAVAILABLE", "최초 설정 서비스를 확인할 수 없습니다.") from None

    @router.post("/verify")
    async def verify(request: Request):
        return await handle(request, False)

    @router.post("/complete")
    async def complete(request: Request):
        return await handle(request, True)

    return router
