"""WEB screens for LOCAL account activation by a one-time setup link."""
import re
from typing import Literal
from uuid import UUID

from fastapi import Request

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
        data = await call(request, "GET", SETUP_API, deadline=5)
        if not isinstance(data.get("accounts"), list):
            raise invalid_response()
        return private_page(request, "account-setup-links.html", {
            **data, "account_writes_enabled": account.get("account_writes_enabled") is True,
        })

    @app.post("/account-registration/password-setup/{user_id}/{action}", name="ui-issue-setup-link")
    async def issue(request: Request, user_id: UUID, action: Literal["issue", "reissue"]):
        check_origin(request)
        await account_for(request, "dept_manager", "admin", write=True)
        suffix = "/reissue" if action == "reissue" else ""
        data = await call(request, "POST", f"/api/v1/auth/applications/{user_id}/password-setup{suffix}",
                          success_status=201, origin=app.state.public_origin, deadline=10)
        token = data.get("token")
        if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
            raise invalid_response()
        return private_page(request, "account-setup-links.html", {
            "link": f"{app.state.public_origin}/password-setup#{token}", "expires_at": data.get("expires_at"),
        }, 201)

    @app.get("/password-setup", name="ui-password-setup")
    async def setup_page(request: Request):
        ensure_local()
        return private_page(request, "password-setup.html")
