"""Same-origin WEB facade, deliberately separate from the public authentication proxy."""
import re

from fastapi import Request
from fastapi.responses import JSONResponse

from ui.api_client import SESSION_COOKIE, ApiFailure, call, invalid_response

ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
READ = re.compile(rf"(?:accounts(?:/candidates)?|applications|(?:accounts|applications)/{ID})")
WRITE = re.compile(rf"(?:applications|accounts/department-head|accounts/me/password|"
                   rf"applications/{ID}/(?:approve|reject|cancel)|accounts/{ID}/(?:lock|unlock|deactivate))")


HIRE_READ = re.compile(rf"(?:hires(?:/context|/me|/{ID}(?:/hr)?)?|notifications)")
HIRE_WRITE = re.compile(rf"(?:hires(?:/preview|/{ID}/hr)?|notifications/{ID}/read)")


def install(web):
    if not web.state.login_required or not web.state.local_login_enabled:
        raise RuntimeError("Protected LOCAL WEB required")

    @web.api_route("/ui/account-api/{path:path}", methods=["GET", "POST"], name="ui-account-api")
    async def gateway(path: str, request: Request):
        write = request.method == "POST"
        paths = (WRITE, HIRE_WRITE) if write else (READ, HIRE_READ)
        if not any(pattern.fullmatch(path) for pattern in paths):
            raise ApiFailure(404, "NOT_FOUND", "경로를 확인하세요.")
        if request.headers.get("authorization") or not getattr(request.state, "account", None):
            raise ApiFailure(403, "FORBIDDEN", "웹 세션이 필요합니다.")
        if request.url.query and (write or path != "accounts" or set(request.query_params) != {"query"}):
            raise ApiFailure(400, "INVALID_INPUT", "검색 조건을 확인하세요.")
        options = {}
        if write:
            if (request.headers.get("origin") != web.state.public_origin or
                    request.headers.get("content-type", "").partition(";")[0].lower() != "application/json"):
                raise ApiFailure(403, "CSRF_REJECTED", "이 페이지에서 다시 요청하세요.")
            body = bytearray()
            async for part in request.stream():
                if len(body) + len(part) > 4096:
                    raise ApiFailure(413, "INVALID_INPUT", "입력 길이를 확인하세요.")
                body.extend(part)
            options.update(content=bytes(body), origin=web.state.public_origin)
        elif request.url.query:
            options.update(params={"query": request.query_params["query"]})
        status = 201 if write and path in ("hires", "applications", "accounts/department-head") else 200
        data = await call(request, request.method, "/api/v1/auth/" + path,
                          deadline=15, success_status=status, **options)
        keys = {"id", "status"}
        if path in ("hires", "hires/preview"):
            keys.update(("activation_date", "login_id"))
        elif path.endswith("/hr"):
            keys.update(("version", "action"))
        if write and (not data.get("status") or data.keys() - keys):
            raise invalid_response()
        response = JSONResponse(data, status_code=status)
        if path == "accounts/me/password":
            response.delete_cookie(SESSION_COOKIE, secure=True, httponly=True, samesite="lax", path="/")
        return response
