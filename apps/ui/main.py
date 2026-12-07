"""Jinja2 and HTMX application for WEB01."""
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit
from uuid import uuid4

from fastapi import FastAPI, Path as RoutePath, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import TemplateError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ui.api_client import ApiFailure, call, invalid_response, make_client

UI_ROOT = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=UI_ROOT / "templates")


def render(request, name, data=None, status_code=200):
    partial = request.headers.get("HX-Request") == "true" and name.startswith("partials/")
    headers = {"Cache-Control": "private, no-store", "Vary": "HX-Request"}
    if partial:
        headers["X-Upmutok-Fragment"] = "true"
    context = {"fragment": name, "departments": {}, "demo_enabled": request.app.state.demo_enabled,
               "local_login_enabled": request.app.state.local_login_enabled,
               "ingestion_enabled": request.app.state.ingestion_enabled, **(data or {})}
    if not partial and name.startswith("partials/"):
        name = "live.html"
    return templates.TemplateResponse(request, name, context, status_code=status_code, headers=headers)


async def page_context(request: Request) -> dict:
    data = await call(request, "GET", "/api/v1/ui/context", deadline=5)
    if not isinstance(data.get("departments"), dict):
        raise invalid_response()
    return data


async def render_result(request, name, data):
    if request.headers.get("HX-Request") != "true":
        try:
            data = {**await page_context(request), **data}
        except ApiFailure:
            # The operation already succeeded. Keep its result available.
            pass
    try:
        return render(request, name, data)
    except (TemplateError, TypeError, ValueError):
        raise invalid_response() from None


def check_origin(request: Request) -> None:
    origin = request.headers.get("Origin")
    if origin is None:
        try:
            referer = urlsplit(request.headers.get("Referer", ""))
            origin = f"{referer.scheme}://{referer.netloc}"
        except ValueError:
            origin = None
    if origin != request.app.state.public_origin:
        raise ApiFailure(403, "CSRF_REJECTED", "이 페이지에서 다시 요청해 주세요.")
    if request.headers.get("Content-Type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
        raise ApiFailure(415, "UNSUPPORTED_FORM", "이 페이지에서 양식을 다시 제출해 주세요.")


def configured_origin(value):
    url = urlsplit(value)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.path not in ("", "/") or url.query or url.fragment or url.port == 0):
        raise ValueError("Configure an HTTP(S) origin without a path or credentials")
    return f"{url.scheme}://{url.netloc}"


def create_app(*, api_origin=None, public_origin=None, demo_enabled=None, transport=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        upstream = configured_origin(api_origin or os.environ["APP_API_ORIGIN"])
        ca_file = os.environ.get("APP_API_CA_FILE")
        if (app.state.local_login_enabled or ca_file) and urlsplit(upstream).scheme != "https":
            raise ValueError("LOCAL login and private CA settings require an HTTPS APP origin")
        async with make_client(upstream, transport, ca_file) as client:
            app.state.api = client
            yield

    app = FastAPI(title="Upmutok UI", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None, max_body_size=64 * 1024)
    app.state.public_origin = configured_origin(public_origin or os.environ.get("WEB_PUBLIC_ORIGIN", "http://127.0.0.1:8010"))
    app.state.demo_enabled = os.getenv("WEB_DEMO_ENABLED") == "true" if demo_enabled is None else demo_enabled
    app.state.local_login_enabled = os.getenv("WEB_LOCAL_LOGIN_ENABLED") == "true"
    app.state.ingestion_enabled = os.getenv("WEB_INGESTION_ENABLED") == "true"
    if app.state.local_login_enabled and urlsplit(app.state.public_origin).scheme != "https":
        raise ValueError("LOCAL login requires a public HTTPS origin")
    if app.state.ingestion_enabled and not app.state.local_login_enabled:
        raise ValueError("Document ingestion requires LOCAL login")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(app.state.public_origin).hostname])
    app.mount("/ui/static", StaticFiles(directory=UI_ROOT / "static"), name="ui-static")

    @app.middleware("http")
    async def identify_request(request, call_next):
        # URL generation follows the configured public TLS origin behind Nginx.
        request.scope["scheme"] = urlsplit(app.state.public_origin).scheme
        request.state.request_id = f"web-{uuid4().hex}"
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.exception_handler(ApiFailure)
    async def api_error(request, error):
        return render(request, "partials/error.html",
                      {"error": error, "trace_id": error.trace_id or request.state.request_id}, error.http_status)

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/readyz")
    async def ready(request: Request):
        await page_context(request)
        return {"status": "ok"}

    @app.get("/")
    @app.get("/ui/")
    async def root():
        return RedirectResponse("/ui")

    @app.get("/ui", name="ui-home")
    async def home(request: Request):
        return render(request, "live.html", await page_context(request))

    @app.get("/ui/start", name="ui-start")
    async def start(request: Request):
        context = await page_context(request)
        destination = "ui-home"
        if context.get("authenticated"):
            role = context.get("role")
            if role == "NEW_HIRE":
                destination = "ui-onboarding"
            elif role in ("ADMIN", "DEPT_MANAGER"):
                destination = "ui-console"
        return RedirectResponse(request.url_for(destination).path, status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.get("/ui/onboarding", name="ui-onboarding")
    async def onboarding(request: Request):
        context = await page_context(request)
        if not context.get("authenticated") or context.get("role") != "NEW_HIRE":
            raise ApiFailure(403, "FORBIDDEN", "신입 계정으로 로그인해 주세요.")
        return render(request, "onboarding.html", context)

    @app.get("/login", name="ui-login")
    async def login(request: Request):
        if not app.state.local_login_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        return render(request, "login.html")

    @app.get("/ui/console", name="ui-console")
    async def console(request: Request):
        if not app.state.local_login_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        try:
            account = await call(request, "GET", "/api/v1/auth/me", deadline=5)
        except ApiFailure as error:
            if error.http_status == 401:
                return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
            raise
        role = account.get("role")
        if role not in ("admin", "dept_manager"):
            raise ApiFailure(403, "FORBIDDEN", "부서장 또는 전사관리자 계정으로 로그인해 주세요.")
        context = await page_context(request)
        return render(request, "console.html", {**context, "console_role": role})

    @app.get("/ui/demo", name="ui-demo")
    async def demo(request: Request):
        if not app.state.demo_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        return render(request, "demo.html")

    @app.post("/ui/search", name="ui-search")
    async def search(request: Request):
        check_origin(request)
        async with request.form(max_fields=32) as fields:
            payload = {"query": fields.get("query", ""), "include_benchmark": fields.get("include_benchmark") == "true",
                       "dept_filter": [code for code in fields.getlist("dept_filter") if code],
                       "cursor": fields.get("cursor")}
        result = await call(request, "POST", "/api/v1/search/documents", json=payload)
        if not {"total", "status", "documents", "reference_templates", "reference_cases", "term_cards", "notices"} <= result.keys():
            raise invalid_response()
        return await render_result(request, "partials/search.html", {"result": result, **payload})

    @app.post("/ui/qa", name="ui-qa")
    async def qa(request: Request):
        check_origin(request)
        async with request.form(max_fields=8) as fields:
            question = fields.get("question", "")
            chat = fields.get("surface") == "chat" and request.headers.get("HX-Request") == "true"
        result = await call(request, "POST", "/api/v1/qa/answers", json={"question": question})
        if "status" not in result or "trace_id" not in result:
            raise invalid_response()
        template = "partials/chat-answer.html" if chat else "partials/answer.html"
        return await render_result(request, template, {"result": result})

    @app.get("/ui/documents/{doc_id}", name="ui-document")
    async def document(request: Request, doc_id: Annotated[str, RoutePath(min_length=1, max_length=64)],
                       doc_version: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
                       chunk_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None):
        if doc_id in (".", "..") or "version_tag" in request.query_params:
            raise ApiFailure(422, "VALIDATION_FAILED", "문서 주소를 확인해 주세요.")
        params = {key: value for key, value in (("doc_version", doc_version), ("chunk_id", chunk_id)) if value is not None}
        result = await call(request, "GET", f"/api/v1/documents/{quote(doc_id, safe='')}", params=params)
        body, location = result.get("body"), result.get("location")
        if not isinstance(body, str) or (location is not None and not isinstance(location, dict)):
            raise invalid_response()
        match = location.get("text") if location and location.get("found") else None
        highlight = body.partition(match) if isinstance(match, str) and match and match in body else None
        return await render_result(request, "partials/document.html", {"document": result, "highlight": highlight})

    return app


app = create_app()
