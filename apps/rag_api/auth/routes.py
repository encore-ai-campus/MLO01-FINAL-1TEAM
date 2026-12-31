"""HTTP interface for browser login and application status."""
from datetime import UTC, datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ValidationError

from rag_api.auth.login import COOKIE
from rag_api.contracts.common import trace_id
from rag_shared.auth_context import AuthContext, get_auth_context, pinned_active_pack, unauthenticated
from rag_shared.errors import ApiError

from .account_policy import ACCOUNT_POLICY

router = APIRouter()


class Credentials(BaseModel):
    identifier: str
    password: str


def same_origin(request):
    expected = request.app.state.login_origin
    origin = request.headers.get("origin")
    if not origin:
        try:
            referrer = urlsplit(request.headers.get("referer", ""))
            origin = f"{referrer.scheme}://{referrer.netloc}"
        except ValueError:
            origin = None
    if origin != expected:
        raise ApiError(403, "INVALID_ORIGIN", "요청을 확인할 수 없습니다.")


async def credentials(request):
    same_origin(request)
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
        raise ApiError(400, "INVALID_INPUT", "아이디와 비밀번호를 입력해 주세요.")
    try:
        data = Credentials.model_validate_json(await request.body())
        if not (0 < len(data.identifier.strip()) <= 64 and
                0 < len(data.password.encode()) <= 72 and
                "@" not in data.identifier and "\x00" not in data.identifier and "\x00" not in data.password):
            raise ValueError
    except (ValidationError, ValueError):
        raise ApiError(400, "INVALID_INPUT", "아이디와 비밀번호를 확인해 주세요.") from None
    return data


async def current_account(request):
    if (request.method == "GET" and request.url.path in ("/api/v1/auth/me", "/api/v1/ui/context", "/admin/v1/packs")
            and request.headers.get("X-Upmutok-Session") == "observe"):
        return await request.app.state.login_service.session(request.cookies.get(COOKIE), observe=True)
    return await request.app.state.login_service.session(request.cookies.get(COOKIE))


async def authenticated_context(request: Request):
    if COOKIE not in request.cookies:
        return await get_auth_context(request)
    account = await current_account(request)
    if not account:
        # Public routes may continue with their usual anonymous ACL. Protected
        # routes still require an active account or call current_account directly.
        return await get_auth_context(request)
    state = request.app.state
    grants = getattr(state, "document_grants", None)
    restricted = (grants is not None or bool(getattr(state, "direct_hires", None))
                  or getattr(state, "auth_mode", None) == "ad")

    async def versions(actor):
        if not restricted:
            return None
        if grants is None:
            return ()
        from uuid import UUID
        result = await grants(actor)
        if type(result) is not tuple or any(type(v) is not UUID for v in result):
            raise ApiError(503, "AUTH_UNAVAILABLE", "권한을 확인할 수 없습니다.")
        return result

    ctx = AuthContext(principal_type="user", user_id=account["user_id"], status="ACTIVE",
                       system_admin=account["role"] in ACCOUNT_POLICY.administration and restricted,
                       restricted_versions=await versions(account),
                       role=account["role"].upper(), dept_code=account["dept_code"],
                       extra_depts=account["extra_depts"], active_pack=pinned_active_pack(request),
                       snapshot_at=datetime.now(UTC))
    if restricted:
        async def recheck():
            fresh = await state.login_service.session(request.cookies.get(COOKIE), observe=True)
            if not fresh:
                raise unauthenticated()
            if (any(fresh[k] != account[k] for k in ("user_id", "role", "dept_code", "extra_depts"))
                    or await versions(fresh) != ctx.restricted_versions):
                raise ApiError(403, "ACL_DENIED", "열람 권한이 변경되었습니다.")

        ctx._recheck = recheck
    return ctx


@router.post("/api/v1/auth/login")
async def login(request: Request, response: Response):
    data = await credentials(request)
    token = await request.app.state.login_service.verify(
        data.identifier, data.password, request.client.host, trace_id=trace_id(request),
    )
    response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": True}


@router.post("/api/v1/auth/applications/status")
async def application_status(request: Request, response: Response):
    data = await credentials(request)
    result = await request.app.state.login_service.verify(
        data.identifier, data.password, request.client.host, application=True,
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/api/v1/auth/me")
async def me(request: Request, response: Response):
    account = await current_account(request)
    if not account:
        raise unauthenticated()
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    available = hasattr(state, "account_database_url")
    return {**dict(account), "account_management_available": available,
            "account_writes_enabled": available and state.account_writes_enabled}


@router.post("/api/v1/auth/logout", status_code=204)
async def logout(request: Request, response: Response):
    same_origin(request)
    await request.app.state.login_service.logout(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"
