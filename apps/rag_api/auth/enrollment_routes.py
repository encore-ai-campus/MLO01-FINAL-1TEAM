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

    Do not mount alongside the legacy link consumer or account writes.
    Receipt exchange needs explicit opt-in and a prior private identity check.
    """
    router = APIRouter(prefix=PREFIX, include_in_schema=False)

    async def handle(request, complete, *, receive=False):
        state = request.app.state
        if (pool is None or controls is None or not getattr(state, "login_origin", None)
                or getattr(state, "account_writes_enabled", False)
                or getattr(state, "login_service", None) is None):
            raise ApiError(503, "AUTH_UNAVAILABLE", "최초 설정 서비스를 확인할 수 없습니다.")
        if getattr(state, "auth_mode", "local") != "local":
            raise ApiError(404, "NOT_FOUND", "사용할 수 없는 경로입니다.")
        if receive and (getattr(state, "setup_receive_enabled", False) is not True
                        or getattr(getattr(state, "direct_hires", None), "provider", None) != "local"):
            raise ApiError(404, "NOT_FOUND", "사용할 수 없는 경로입니다.")
        same_origin(request)
        if (request.headers.get("origin") != state.login_origin or request.query_params
                or request.headers.get("authorization") or request.cookies.get(COOKIE)):
            raise ApiError(403, "FORBIDDEN", "설정 화면에서 다시 시도해 주세요.")
        invalid = JSONResponse({"status": "invalid"}, headers=PRIVATE)
        if receive:
            from rag_api.contracts.common import trace_id
            invalid = JSONResponse({"error": {"code": "INVALID_PROOF", "trace_id": trace_id(request),
                                              "message": "본인 확인을 다시 진행하세요."}},
                                   status_code=400, headers=PRIVATE)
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
            if receive:
                expected = {"identity_proof"}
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
                if receive:
                    from .web_receipt import exchange
                    return JSONResponse(await exchange(conn, controls, fields["identity_proof"]), headers=PRIVATE)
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

    @router.post("/receive")
    async def receive(request: Request):
        return await handle(request, False, receive=True)

    @router.post("/verify")
    async def verify(request: Request):
        return await handle(request, False)

    @router.post("/complete")
    async def complete(request: Request):
        return await handle(request, True)

    return router
