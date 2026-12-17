"""WEB screens for LOCAL account activation by a one-time setup link."""
import json
import re
from typing import Literal
from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse

from ui.api_client import ApiFailure, call, invalid_response

SETUP_API = "/api/v1/auth/applications/password-setup"
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
PRIVATE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; script-src 'self'; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}


def install(app, render, check_origin, account_for):
    def ensure_local():
        if not app.state.local_login_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")

    def private_page(request, name, data=None, status_code=200):
        response = render(request, name, {**(data or {}), "local_assets_only": True}, status_code)
        response.headers.update(PRIVATE_HEADERS)
        return response

    @app.get("/account-registration/password-setup", name="ui-setup-links")
    async def links(request: Request):
        account = await account_for(request, "dept_manager", "admin")
        if account.get("account_writes_enabled") is not True or account.get("password_setup_available") is not True:
            raise ApiFailure(409, "ACCOUNT_POLICY_PENDING", "설정 링크 발급이 비활성 상태입니다.")
        data = await call(request, "GET", SETUP_API, deadline=5)
        if not isinstance(data.get("accounts"), list):
            raise invalid_response()
        return private_page(request, "account-setup-links.html", {
            "accounts": data["accounts"], "account_writes_enabled": True,
        })

    @app.post("/account-registration/password-setup/{user_id}/{action}", name="ui-issue-setup-link")
    async def issue(request: Request, user_id: UUID, action: Literal["issue", "reissue"]):
        check_origin(request)
        await account_for(request, "dept_manager", "admin", write=True)
        suffix = "/reissue" if action == "reissue" else ""
        data = await call(request, "POST", f"/api/v1/auth/applications/{user_id}/password-setup{suffix}",
                          success_status=201, origin=app.state.public_origin, deadline=10)
        token = data.get("token")
        if data.get("status") != "issued" or not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
            raise invalid_response()
        return private_page(request, "account-setup-links.html", {
            "link": f"{app.state.public_origin}/password-setup#{token}", "expires_at": data.get("expires_at"),
        }, 201)

    @app.get("/password-setup", name="ui-password-setup")
    async def setup_page(request: Request):
        ensure_local()
        return private_page(request, "password-setup.html")

    @app.post("/password-setup/{action}", name="ui-consume-setup")
    async def consume(request: Request, action: Literal["verify", "complete"]):
        ensure_local()
        if request.headers.get("origin") != app.state.public_origin:
            raise ApiFailure(403, "CSRF_REJECTED", "이 페이지에서 다시 요청해 주세요.")
        error = {"error": {"message": "설정 링크와 비밀번호 조건을 확인해 주세요."}}
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return JSONResponse(error, 400, headers=PRIVATE_HEADERS)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                return JSONResponse(error, 413, headers=PRIVATE_HEADERS)
            body.extend(chunk)
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict) or not all(isinstance(v, str) for v in payload.values()):
                return JSONResponse(error, 400, headers=PRIVATE_HEADERS)
            result = await call(request, "POST", f"{SETUP_API}/{action}", anonymous=True,
                                origin=app.state.public_origin, deadline=12, json=payload)
        except (ValueError, RecursionError):
            return JSONResponse(error, 400, headers=PRIVATE_HEADERS)
        except ApiFailure as exc:
            return JSONResponse(error, exc.http_status, headers=PRIVATE_HEADERS)
        fields = ("status", "login_id", "min_length") if action == "verify" else ("status",)
        return JSONResponse({k: result[k] for k in fields if k in result}, headers=PRIVATE_HEADERS)
