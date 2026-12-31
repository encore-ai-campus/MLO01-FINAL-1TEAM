"""WEB screens for LOCAL account activation by a one-time setup link."""
import json
import re
from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse

from ui.api_client import ApiFailure, SESSION_COOKIE, call

SETUP_API = "/api/v1/auth/applications/password-setup"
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

    @app.get("/password-setup", name="ui-password-setup")
    async def setup_page(request: Request):
        ensure_local()
        return private_page(request, "password-setup.html", {
            "setup_receive_enabled": getattr(app.state, "setup_receive_enabled", False) is True,
        })

    @app.post("/password-setup/{action}", name="ui-consume-setup")
    async def consume(request: Request, action: Literal["verify", "complete", "receive"]):
        ensure_local()
        if request.headers.get("origin") != app.state.public_origin:
            raise ApiFailure(403, "CSRF_REJECTED", "이 페이지에서 다시 요청해 주세요.")
        error = {"error": {"message": "설정 링크와 비밀번호 조건을 확인해 주세요."}}
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return JSONResponse(error, 400, headers=PRIVATE_HEADERS)
        if action == "receive":
            if getattr(app.state, "setup_receive_enabled", False) is not True:
                return JSONResponse(error, 404, headers=PRIVATE_HEADERS)
            if request.query_params or SESSION_COOKIE in request.cookies or request.headers.get("authorization"):
                return JSONResponse(error, 403, headers=PRIVATE_HEADERS)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                return JSONResponse(error, 413, headers=PRIVATE_HEADERS)
            body.extend(chunk)
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict) or not all(isinstance(v, str) for v in payload.values()):
                return JSONResponse(error, 400, headers=PRIVATE_HEADERS)
            if action == "receive" and payload.keys() != {"identity_proof"}:
                return JSONResponse(error, 400, headers=PRIVATE_HEADERS)
            result = await call(request, "POST", f"{SETUP_API}/{action}", anonymous=True,
                                origin=app.state.public_origin, deadline=12, json=payload)
        except (ValueError, RecursionError):
            return JSONResponse(error, 400, headers=PRIVATE_HEADERS)
        except ApiFailure as exc:
            return JSONResponse(error, exc.http_status, headers=PRIVATE_HEADERS)
        fields = ("status", "login_id", "min_length") if action == "verify" else ("status",)
        if action == "receive":
            if (result.get("status") != "issued" or type(result.get("token")) is not str
                    or not re.fullmatch("[A-Za-z0-9_-]{43}", result["token"])):
                return JSONResponse(error, 503, headers=PRIVATE_HEADERS)
            fields = ("status", "token")
        return JSONResponse({k: result[k] for k in fields if k in result}, headers=PRIVATE_HEADERS)
