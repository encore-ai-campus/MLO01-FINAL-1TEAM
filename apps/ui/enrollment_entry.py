"""Explicit opt-in composition with the separately reviewed LOCAL setup screen.

No global app changes. Only setup and its static assets enter this sub-application.
All workspace access, login and staff requests retain WEB's own protections.
"""
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ui.api_client import ApiFailure


def create_reviewed_web(**options):
    """Opt-in WEB factory. The default WEB app does not expose these routes."""
    from ui.main import create_app
    return reviewed_site(create_app(**options))


def reviewed_site(web):
    from ui import account_gateway, password_setup
    entry = with_setup(web, password_setup)
    account_gateway.install(web)
    return entry


def with_setup(web, screen=None):
    if screen is None:
        return web
    origin = web.state.public_origin
    if not web.state.login_required or not web.state.local_login_enabled or urlsplit(origin).scheme != "https":
        raise RuntimeError("Protected HTTPS LOCAL site required")
    root = Path(screen.__file__).resolve().parent
    layout = Path(__file__).resolve().parent
    templates = Jinja2Templates(directory=[root / "templates", layout / "templates"])
    setup = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)
    setup.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(origin).hostname])
    setup.state.public_origin = origin
    setup.state.local_login_enabled = True
    setup.state.login_required = True
    assets = {"js/password-setup.js", "css/password-setup.css"}
    methods = {"/password-setup": "GET", "/password-setup/verify": "POST",
               "/password-setup/complete": "POST", **{"/ui/static/" + a: "GET" for a in assets}}

    setup.state.setup_receive_enabled = getattr(web.state, "setup_receive_enabled", False) is True
    if setup.state.setup_receive_enabled:
        methods["/password-setup/receive"] = "POST"

    def render(request, name, values, status):
        return templates.TemplateResponse(request, name, values, status_code=status)

    def deny(*args, **kwargs):
        raise ApiFailure(403, "FORBIDDEN", "허용되지 않은 작업입니다.")

    screen.install(setup, render, deny, deny)
    names = {"ui-password-setup", "ui-consume-setup"}
    setup.router.routes[:] = [r for r in setup.routes if r.name in names]
    if len(setup.routes) != 2 or {r.name for r in setup.routes} != names:
        raise RuntimeError("Unexpected setup route contract")

    @setup.get("/ui/static/{path:path}", name="ui-static")
    async def asset(path: str):
        if path not in assets:
            deny()
        return FileResponse(root / "static" / path)

    def reject(code):
        return JSONResponse({"error": {"message": "설정 요청을 확인할 수 없습니다."}},
                            status_code=code, headers=screen.PRIVATE_HEADERS)

    @setup.exception_handler(ApiFailure)
    async def failure(request, error):
        return reject(error.http_status)

    @setup.middleware("http")
    async def private(request: Request, call_next):
        if request.url.query or request.method != methods.get(request.url.path):
            return reject(404)
        if not web.state.local_login_enabled or not getattr(web.state, "api", None):
            return reject(503)
        request.state.request_id = "web-" + uuid4().hex
        setup.state.api = web.state.api
        return await call_next(request)

    async def dispatch(scope, receive, send):
        target = setup if scope["type"] == "http" and scope["path"] in methods else web
        await target(scope, receive, send)

    dispatch.web = web
    return dispatch
