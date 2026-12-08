"""Jinja2 and HTMX application for WEB01."""
import os
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from fastapi import FastAPI, Path as RoutePath, Query, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import TemplateError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ui.api_client import ApiFailure, call, invalid_response, make_client
from ui import password_setup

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
    if request.app.state.local_login_enabled and data.get("authenticated"):
        account = await call(request, "GET", "/api/v1/auth/me", deadline=5)
        data["account"] = account
        data["role"] = str(account.get("role", "")).upper()
        data["account_dept"] = account.get("dept_code") or data.get("account_dept")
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
    # Like APP, Uvicorn may only accept forwarding headers from named proxy peers.
    trusted = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
    try:
        if any(ip_address(peer).is_unspecified for peer in trusted.split(",")):
            raise ValueError
    except ValueError:
        raise RuntimeError("FORWARDED_ALLOW_IPS must contain only explicit proxy IP addresses") from None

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
    if app.state.ingestion_enabled and not app.state.local_login_enabled:
        raise ValueError("Document ingestion requires LOCAL login")
    if app.state.local_login_enabled and urlsplit(app.state.public_origin).scheme != "https":
        raise ValueError("LOCAL login requires a public HTTPS origin")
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
        if error.http_status == 401 and app.state.local_login_enabled:
            headers = {"Cache-Control": "private, no-store", "Vary": "HX-Request"}
            if request.headers.get("HX-Request") == "true":
                return Response(status_code=204, headers={**headers, "HX-Redirect": "/login"})
            return RedirectResponse("/login", status_code=303, headers=headers)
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

    @app.get("/ui/guest", name="ui-guest")
    async def guest(request: Request):
        return render(request, "live.html", {"authenticated": False, "guest_mode": True})

    @app.get("/ui/start", name="ui-start")
    async def start(request: Request):
        context = await page_context(request)
        role = context.get("role") if context.get("authenticated") else None
        destination = {
            "ADMIN": "ui-console", "DEPT_MANAGER": "ui-console", "NEW_HIRE": "ui-onboarding",
        }.get(role, "ui-home")
        return RedirectResponse(request.url_for(destination).path, status_code=303,
                                headers={"Cache-Control": "no-store"})

    @app.get("/ui/console", name="ui-console")
    async def console(request: Request):
        context = await page_context(request)
        account = context.get("account")
        if not account:
            raise ApiFailure(401, "UNAUTHENTICATED", "로그인이 필요합니다.")
        if account.get("role") not in ("admin", "dept_manager"):
            raise ApiFailure(403, "FORBIDDEN", "부서장 또는 전사관리자 계정으로 로그인해 주세요.")
        count = 0
        if account.get("can_approve_applications") is True:
            pending = await call(request, "GET", "/api/v1/auth/applications", deadline=5)
            applications = pending.get("applications")
            if not isinstance(applications, list):
                raise invalid_response()
            count = len(applications)
        return render(request, "erp-overview.html", {**context, "pending_count": count})

    @app.get("/ui/onboarding", name="ui-onboarding")
    async def onboarding(request: Request):
        context = await page_context(request)
        if not context.get("authenticated"):
            raise ApiFailure(401, "UNAUTHENTICATED", "로그인이 필요합니다.")
        if context.get("role") != "NEW_HIRE":
            raise ApiFailure(403, "FORBIDDEN", "신입 계정으로 로그인해 주세요.")
        return render(request, "onboarding.html", context)

    @app.get("/login", name="ui-login")
    async def login(request: Request):
        if not app.state.local_login_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        return render(request, "login.html", {"setup_complete": request.query_params.get("setup") == "complete"})

    async def account_for(request: Request, *roles: str, write: bool = False, approval: bool = False):
        if not app.state.local_login_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        account = await call(request, "GET", "/api/v1/auth/me", deadline=5)
        if account.get("role") not in roles:
            raise ApiFailure(403, "FORBIDDEN", "이 작업을 수행할 권한이 없습니다.")
        if account.get("account_management_available") is not True:
            raise ApiFailure(404, "NOT_FOUND", "계정관리 기능을 사용할 수 없습니다.")
        if approval and account.get("can_approve_applications") is not True:
            raise ApiFailure(403, "FORBIDDEN", "이 작업을 수행할 권한이 없습니다.")
        if write and account.get("account_writes_enabled") is not True:
            raise ApiFailure(409, "ACCOUNT_POLICY_PENDING", "계정 등록·승인은 활성화 정책 승인 후 사용할 수 있습니다.")
        return account

    async def account_page(request: Request, *, approval: bool = False):
        roles = ("admin", "dept_manager") if approval else ("dept_manager",)
        account = await account_for(request, *roles, approval=approval)
        applications = []
        departments = {}
        if approval:
            pending = await call(request, "GET", "/api/v1/auth/applications", deadline=5)
            applications = pending.get("applications")
            if not isinstance(applications, list):
                raise invalid_response()
            departments = (await page_context(request))["departments"]
        return render(request, "account-registration.html", {
            "approval_page": approval,
            "cross_department_approved": approval and request.query_params.get("result") == "approved",
            "authenticated": True,
            "account": account,
            "role": account["role"].upper(),
            "account_dept": account.get("dept_code"),
            "account_writes_enabled": account.get("account_writes_enabled") is True,
            "applications": applications,
            "departments": departments,
        })

    @app.get("/account-registration/team", name="ui-team-registration")
    async def team_registration(request: Request):
        return await account_page(request)

    @app.get("/account-registration/admin", name="ui-admin-approval")
    async def admin_approval(request: Request):
        return await account_page(request, approval=True)

    @app.post("/account-registration/team", name="ui-create-account")
    async def create_account(request: Request):
        check_origin(request)
        await account_for(request, "dept_manager", write=True)
        async with request.form(max_fields=4) as fields:
            data = {"identifier": fields.get("identifier"), "name": fields.get("name")}
        result = await call(request, "POST", "/api/v1/auth/applications", success_status=201,
                            origin=app.state.public_origin, deadline=10, json=data)
        if not isinstance(result.get("login_id"), str) or not result["login_id"]:
            raise invalid_response()
        response = render(request, "account-receipt.html", {
            "login_id": result["login_id"], "local_assets_only": True,
        }, 201)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'"
        return response

    @app.post("/account-registration/admin/{user_id}/approve", name="ui-approve-account")
    async def approve_account(request: Request, user_id: UUID):
        check_origin(request)
        account = await account_for(request, "admin", "dept_manager", write=True, approval=True)
        async with request.form(max_fields=4) as fields:
            data = {"dept_code": fields.get("dept_code"), "role": fields.get("role")}
        await call(request, "POST", f"/api/v1/auth/applications/{user_id}/approve",
                   origin=app.state.public_origin, deadline=10, json=data)
        location = "/account-registration/password-setup"
        if account["role"] == "dept_manager" and data["dept_code"] != account["dept_code"]:
            location = "/account-registration/admin?result=approved"
        return RedirectResponse(location, status_code=303,
                                headers={"Cache-Control": "private, no-store"})

    @app.post("/account-registration/admin/{user_id}/review", name="ui-review-account")
    async def review_account(request: Request, user_id: UUID):
        check_origin(request)
        await account_for(request, "admin", "dept_manager", write=True, approval=True)
        async with request.form(max_fields=4) as fields:
            data = {"decision": fields.get("decision"), "reason": fields.get("reason")}
        await call(request, "POST", f"/api/v1/auth/applications/{user_id}/review",
                   origin=app.state.public_origin, deadline=10, json=data)
        return RedirectResponse("/account-registration/admin", status_code=303,
                                headers={"Cache-Control": "private, no-store"})


    password_setup.install(app, render, check_origin, account_for)

    @app.get("/ui/demo", name="ui-demo")
    async def demo(request: Request):
        if not app.state.demo_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        return render(request, "demo.html")

    @app.post("/ui/search", name="ui-search")
    @app.post("/ui/guest/search", name="ui-guest-search")
    async def search(request: Request):
        guest_mode = request.scope["route"].name == "ui-guest-search"
        check_origin(request)
        async with request.form(max_fields=32) as fields:
            payload = {"query": fields.get("query", ""), "include_benchmark": fields.get("include_benchmark") == "true",
                       "dept_filter": [code for code in fields.getlist("dept_filter") if code],
                       "cursor": fields.get("cursor")}
        result = await call(request, "POST", "/api/v1/search/documents", anonymous=guest_mode, json=payload)
        if not {"total", "status", "documents", "reference_templates", "reference_cases", "term_cards", "notices"} <= result.keys():
            raise invalid_response()
        data = {"result": result, **payload}
        if guest_mode:
            data.update(authenticated=False, guest_mode=True)
        return await render_result(request, "partials/search.html", data)

    @app.post("/ui/qa", name="ui-qa")
    async def qa(request: Request):
        check_origin(request)
        async with request.form(max_fields=11) as fields:
            payload = {"question": fields.get("question", "")}
            chat = fields.get("surface") == "chat" and request.headers.get("HX-Request") == "true"
            doc_ids = [value for value in fields.getlist("doc_ids") if value]
            if doc_ids:
                payload["doc_ids"] = doc_ids
        result = await call(request, "POST", "/api/v1/qa/answers", json=payload)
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
