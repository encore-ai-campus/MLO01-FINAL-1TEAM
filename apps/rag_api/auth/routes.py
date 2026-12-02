"""HTTP interface for browser login and application status."""
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, ValidationError

from rag_api.auth.login import COOKIE
from rag_api.contracts.common import trace_id
from rag_shared.auth_context import AuthContext, unauthenticated
from rag_shared.errors import ApiError

router = APIRouter()
ASSETS = Path(__file__).with_name("web")


class Credentials(BaseModel):
    identifier: str
    password: str


def same_origin(request):
    expected = request.app.state.login_origin
    origin = request.headers.get("origin")
    if not origin:
        referrer = urlsplit(request.headers.get("referer", ""))
        origin = f"{referrer.scheme}://{referrer.netloc}"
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
    return await request.app.state.login_service.session(request.cookies.get(COOKIE))


async def authenticated_context(request: Request):
    account = await current_account(request)
    if not account:
        raise unauthenticated()
    return AuthContext(principal_type="user", user_id=account["user_id"], status="ACTIVE",
                       role=account["role"].upper(), dept_code=account["dept_code"],
                       extra_depts=account["extra_depts"], active_pack=request.app.state.active_pack,
                       snapshot_at=datetime.now(UTC))


@router.get("/login")
async def page():
    return FileResponse(ASSETS / "login.html", headers={"Cache-Control": "no-store"})


@router.get("/")
async def home(request: Request):
    if not await current_account(request):
        return RedirectResponse("/login", headers={"Cache-Control": "no-store"})
    return FileResponse(ASSETS / "home.html", headers={"Cache-Control": "no-store"})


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
    return dict(account)


@router.post("/api/v1/auth/logout", status_code=204)
async def logout(request: Request, response: Response):
    same_origin(request)
    await request.app.state.login_service.logout(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"
