"""HTTP interface for browser login and application status."""
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from rag_api.auth import registration
from rag_api.auth.login import COOKIE
from rag_api.contracts.common import trace_id
from rag_shared.auth_context import AuthContext, unauthenticated
from rag_shared.errors import ApiError

router = APIRouter()
UI = Path(__file__).resolve().parents[2] / "ui"
ASSETS = UI / "static" / "login"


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
    return FileResponse(UI / "templates" / "login.html", headers={"Cache-Control": "no-store"})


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


class RegistrationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identifier: str
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dept_code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    role: Literal["employee", "new_hire"]


async def staff_account(request: Request, role: str):
    account = await current_account(request)
    if not account:
        raise unauthenticated()
    if account["role"] != role:
        raise ApiError(403, "FORBIDDEN", "이 작업을 수행할 권한이 없습니다.")
    return account


async def form_payload(request: Request, model: type[BaseModel]):
    same_origin(request)
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/json":
        raise ApiError(400, "INVALID_INPUT", "입력 항목을 확인해 주세요.")
    try:
        return model.model_validate_json(await request.body())
    except ValidationError:
        raise ApiError(400, "INVALID_INPUT", "입력 항목을 확인해 주세요.") from None


REGISTRATION_ROUTES = {"dept_manager": "account-registration-team", "admin": "account-registration-admin"}


@router.get("/account-registration", include_in_schema=False)
async def registration_page(request: Request):
    account = await current_account(request)
    if not account:
        return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
    route = REGISTRATION_ROUTES.get(account["role"])
    if not route:
        raise ApiError(403, "FORBIDDEN", "팀장 또는 관리자 계정으로 접속해 주세요.")
    return RedirectResponse(request.url_for(route).path, status_code=303, headers={"Cache-Control": "no-store"})


async def registration_step(request: Request, role: str):
    account = await current_account(request)
    if not account:
        return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
    if account["role"] != role:
        raise ApiError(403, "FORBIDDEN", "이 메뉴를 이용할 권한이 없습니다.")
    return FileResponse(UI / "templates" / "account-registration.html", headers={"Cache-Control": "no-store"})


@router.get("/account-registration/team", name="account-registration-team", include_in_schema=False)
async def team_registration_page(request: Request):
    return await registration_step(request, "dept_manager")


@router.get("/account-registration/admin", name="account-registration-admin", include_in_schema=False)
async def admin_registration_page(request: Request):
    return await registration_step(request, "admin")


@router.post("/api/v1/auth/applications", status_code=201)
async def register_application(request: Request, response: Response):
    actor = await staff_account(request, "dept_manager")
    data = await form_payload(request, RegistrationInput)
    login_id = data.identifier.strip().lower()
    if not 0 < len(login_id) <= 64 or "@" in login_id or "\x00" in login_id or "\x00" in data.name:
        raise ApiError(400, "INVALID_INPUT", "아이디와 이름을 확인해 주세요.")
    response.headers["Cache-Control"] = "no-store"
    return await registration.register(request.app.state.login_service.pool, actor["user_id"], login_id,
                                       data.name, request.client.host)


@router.get("/api/v1/auth/applications")
async def review_applications(request: Request, response: Response):
    await staff_account(request, "admin")
    response.headers["Cache-Control"] = "no-store"
    return {"applications": await registration.pending_accounts(request.app.state.login_service.pool)}


@router.post("/api/v1/auth/applications/{user_id}/approve")
async def approve_application(user_id: UUID, request: Request, response: Response):
    actor = await staff_account(request, "admin")
    data = await form_payload(request, ApprovalInput)
    if "\x00" in data.dept_code:
        raise ApiError(400, "INVALID_INPUT", "부서 코드를 확인해 주세요.")
    response.headers["Cache-Control"] = "no-store"
    return await registration.approve(request.app.state.login_service.pool, actor["user_id"], user_id,
                                      data.dept_code, data.role, request.client.host)
