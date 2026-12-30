"""Production Jinja2 + HTMX WEB01 application (업무톡 Enterprise v10.0)."""
from contextlib import asynccontextmanager
from datetime import date
from hashlib import sha256
from ipaddress import ip_address
import secrets
from time import monotonic
import os
from pathlib import Path
import re
from typing import Annotated
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Path as RoutePath, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import TemplateError
from starlette.datastructures import UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ui.paths import BrowserPaths, canonical, clean_location
from ui.api_client import SESSION_COOKIE, ApiFailure, call, call_pipe, invalid_response, make_client

UI_ROOT = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=UI_ROOT / "templates")

DOC_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEPT_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
SAFE_SECURITY_LEVELS = frozenset({"A", "B", "C", "D"})
SAFE_DOC_TYPES = frozenset({"official_policy", "ojt_guide", "standard_template", "benchmark_reference"})


def render(request, name, data=None, status_code=200):
    partial = request.headers.get("HX-Request") == "true" and name.startswith("partials/")
    headers = {"Cache-Control": "private, no-store", "Vary": "HX-Request"}
    if partial:
        headers["X-Upmutok-Fragment"] = "true"
    context = {
        "fragment": name,
        "departments": {},
        "authenticated": False,
        "account": None,
        "account_dept": None,
        "ojt_questions": [],
        "public_docs": [],
        "guest_mode": False,
        "local_login_enabled": request.app.state.local_login_enabled,
        "document_revision_enabled": request.app.state.document_revision_enabled,
        "extended_api_enabled": request.app.state.extended_api_enabled,
        "workflow_capabilities": None,
        "today_iso": date.today().isoformat(),
        **(data or {}),
    }
    account = context.get("account") or {}
    review_dept = getattr(request.app.state, "hr_review_department", None)
    context["can_hr_review"] = bool(
        review_dept and context.get("authenticated") is True
        and account.get("role") == "dept_manager" and account.get("dept_code") == review_dept
    )
    if context.get("workflow_capabilities") is None:
        context["workflow_capabilities"] = _effective_workflow_caps(
            context, local_login=request.app.state.local_login_enabled, extended=request.app.state.extended_api_enabled
        )
    if not partial and name.startswith("partials/"):
        name = "live.html"
    return templates.TemplateResponse(request, name, context, status_code=status_code, headers=headers)


def _effective_workflow_caps(ctx: dict, *, local_login: bool, extended: bool) -> dict:
    raw = ctx.get("workflow_capabilities")
    authenticated = local_login and ctx.get("authenticated") is True
    if authenticated and isinstance(raw, dict):
        def choices(name, permitted):
            values = raw.get(name)
            if not isinstance(values, list) or any(not isinstance(v, str) or v not in permitted for v in values):
                return []
            return values

        types = choices("allowed_doc_types", SAFE_DOC_TYPES)
        levels = choices("allowed_security_levels", SAFE_SECURITY_LEVELS)
        modes = choices("allowed_modes", {"new", "new_version"})
        return {
            "can_upload": raw.get("can_upload") is True and bool(types and levels and modes),
            "can_review": raw.get("can_review") is True,
            "allowed_doc_types": types,
            "allowed_security_levels": levels,
            "allowed_modes": modes,
            "own_dept_only": raw.get("own_dept_only") is not False,
            "always_requires_review": raw.get("always_requires_review") is not False,
            "auto_publish_doc_types": choices("auto_publish_doc_types", types),
            "auto_publish_security_levels": choices("auto_publish_security_levels", levels),
            "auto_publish_modes": choices("auto_publish_modes", modes),
        }
    account = ctx.get("account") if isinstance(ctx.get("account"), dict) else None
    role = str((account or {}).get("role") or "").lower()
    # The deployed pre-capability contract derives these two roles from APP /auth/me.
    legacy = authenticated and not extended and "workflow_capabilities" not in ctx
    privileged = legacy and role in ("admin", "dept_manager")
    is_admin = legacy and role == "admin"
    return {
        "can_upload": privileged,
        "can_review": privileged,
        "allowed_doc_types": ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"] if privileged else [],
        "allowed_security_levels": (["C", "B", "A", "D"] if is_admin else ["C", "B", "A"]) if privileged else [],
        "allowed_modes": ["new", "new_version"] if privileged else [],
        "own_dept_only": not is_admin,
        "always_requires_review": False,
        "auto_publish_doc_types": ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"] if is_admin else (["ojt_guide", "standard_template"] if privileged else []),
        "auto_publish_security_levels": (["C", "B", "A", "D"] if is_admin else ["C", "B"]) if privileged else [],
        "auto_publish_modes": ["new", "new_version"] if privileged else [],
    }


def session_unavailable(trace_id=""):
    return ApiFailure(503, "SESSION_UNAVAILABLE", "로그인 상태를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.", trace_id)


async def verified_session(request: Request):
    """Only the APP session endpoint can establish identity, including on first visit."""
    if not request.app.state.local_login_enabled or request.app.state.api is None:
        raise session_unavailable()
    try:
        account = await call(request, "GET", "/api/v1/auth/me", deadline=5)
    except ApiFailure as exc:
        if exc.http_status == 401 and exc.code == "UNAUTHENTICATED":
            return None
        if exc.http_status == 429:
            raise
        raise session_unavailable(exc.trace_id) from None

    user_id = account.get("user_id")
    name = account.get("name")
    if (not request.cookies.get(SESSION_COOKIE)
            or not isinstance(user_id, str)
            or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", user_id)
            or not UUID(user_id).int
            or not isinstance(name, str) or not name.strip()
            or "dept_code" not in account
            or (account["dept_code"] is not None and
                (not isinstance(account["dept_code"], str) or not DEPT_CODE_RE.fullmatch(account["dept_code"])))
            or not isinstance(account.get("role"), str) or not account["role"].strip()):
        raise session_unavailable()
    if account["role"] not in ("employee", "new_hire", "dept_manager", "admin"):
        raise ApiFailure(403, "ROLE_UNSUPPORTED", "이 계정의 업무 권한을 확인해 주세요.")
    return account


async def protect_workspace(request: Request):
    # Route names are resolved by FastAPI, never taken from user-supplied headers.
    if not request.app.state.login_required or request.scope["route"].name in ("health", "ready"):
        return
    request.state.account = await verified_session(request)
    if request.state.account is not None:
        # Validate the same principal before rendering or forwarding any protected action.
        request.state.workspace_context = await page_context(request)
    elif request.scope["route"].name not in ("root", "ui-login"):
        raise ApiFailure(401, "UNAUTHENTICATED", "로그인이 필요합니다.")


async def page_context(request: Request) -> dict:
    if hasattr(request.state, "workspace_context"):
        return dict(request.state.workspace_context)
    try:
        data = await call(request, "GET", "/api/v1/ui/context", deadline=5)
    except ApiFailure as exc:
        # A missing or inconsistent context after /me must not bounce through /login.
        if request.app.state.login_required and exc.http_status in (401, 404, 502, 504):
            raise session_unavailable(exc.trace_id) from None
        raise
    if not isinstance(data.get("departments"), dict):
        if request.app.state.login_required:
            raise session_unavailable()
        raise invalid_response()
    data["account"] = None
    if request.app.state.login_required:
        account = request.state.account
        if (not {"account_user_id", "account_role", "account_dept"} <= data.keys()
                or data.get("authenticated") is not (account is not None)
                or data.get("account_user_id") != (account and account["user_id"])
                or data.get("account_role") != (account and account["role"])
                or data.get("account_dept") != (account and account.get("dept_code"))):
            raise session_unavailable()
        data["account"] = account
    elif request.app.state.local_login_enabled and data.get("authenticated") is True:
        data["account"] = await call(request, "GET", "/api/v1/auth/me", deadline=5)
    questions = data.get("ojt_questions")
    data["ojt_questions"] = ([question for question in questions if isinstance(question, str) and question.strip()][:3]
                             if isinstance(questions, list) else [])
    data["workflow_capabilities"] = _effective_workflow_caps(
        data, local_login=request.app.state.local_login_enabled, extended=request.app.state.extended_api_enabled
    )
    return data


async def optional_api(coro):
    """Call an optional/pending-merge backend endpoint without crashing the page when unavailable."""
    try:
        return await coro, None
    except ApiFailure as exc:
        return None, exc


async def render_result(request, name, data):
    if request.headers.get("HX-Request") != "true":
        try:
            data = {**await page_context(request), **data}
        except ApiFailure:
            if request.app.state.login_required:
                raise
    try:
        return render(request, name, data)
    except (TemplateError, TypeError, ValueError):
        raise invalid_response() from None


def check_origin(request: Request, *, allow_multipart: bool = False) -> None:
    origin = request.headers.get("Origin")
    if origin is None:
        try:
            referer = urlsplit(request.headers.get("Referer", ""))
            origin = f"{referer.scheme}://{referer.netloc}"
        except ValueError:
            origin = None
    if origin != request.app.state.public_origin:
        raise ApiFailure(403, "CSRF_REJECTED", "이 페이지에서 다시 요청해 주세요.")
    ctype = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    allowed = {"application/x-www-form-urlencoded"}
    if allow_multipart:
        allowed.add("multipart/form-data")
    if ctype not in allowed:
        raise ApiFailure(415, "UNSUPPORTED_FORM", "이 페이지에서 양식을 다시 제출해 주세요.")


def valid_doc_id(value) -> bool:
    return isinstance(value, str) and value not in (".", "..") and DOC_ID_RE.fullmatch(value) is not None


def require_doc_id(value):
    if not valid_doc_id(value):
        raise ApiFailure(422, "VALIDATION_FAILED", "문서 식별자를 확인해 주세요.")


def document_return_url(value: str, default: str, *, standard: bool = False) -> str:
    allowed = ("/ui/admin/documents", "/ui/manager/docs")
    if standard:
        allowed += ("/admin/documents", "/manager/documents")
    parsed = urlsplit(value) if value.startswith(allowed) else None
    if parsed and parsed.path in allowed:
        return parsed.path + (f"?{parsed.query}" if parsed.query else "")
    return default


def configured_origin(value):
    url = urlsplit(value)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.path not in ("", "/") or url.query or url.fragment or url.port == 0):
        raise ValueError("Configure an HTTP(S) origin without a path or credentials")
    return f"{url.scheme}://{url.netloc}"


def create_app(*, api_origin=None, pipe_origin=None, public_origin=None, transport=None,
               pipe_transport=None) -> FastAPI:
    trusted = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
    try:
        if any(ip_address(peer).is_unspecified for peer in trusted.split(",")):
            raise ValueError
    except ValueError:
        raise RuntimeError("FORWARDED_ALLOW_IPS must contain only explicit proxy IP addresses") from None

    @asynccontextmanager
    async def lifespan(app):
        raw_api = api_origin or os.environ.get("APP_API_ORIGIN")
        if not raw_api and app.state.login_required:
            app.state.api = app.state.pipe_api = None
            yield
            return
        upstream = configured_origin(raw_api or os.environ["APP_API_ORIGIN"])
        raw_pipe = pipe_origin or os.environ.get("PIPE_API_ORIGIN")
        pipe_upstream = configured_origin(raw_pipe) if raw_pipe else None
        ca_file = os.environ.get("APP_API_CA_FILE")
        pipe_ca_file = os.environ.get("PIPE_API_CA_FILE") or ca_file
        if (app.state.local_login_enabled or ca_file) and urlsplit(upstream).scheme != "https":
            raise ValueError("LOCAL login and private CA settings require an HTTPS APP origin")
        if pipe_upstream and urlsplit(pipe_upstream).scheme != "https":
            raise ValueError("PIPE requires an HTTPS origin")
        async with make_client(upstream, transport, ca_file) as client:
            app.state.api = client
            if pipe_upstream:
                async with make_client(pipe_upstream, pipe_transport, pipe_ca_file) as pipe_client:
                    app.state.pipe_api = pipe_client
                    yield
            else:
                app.state.pipe_api = None
                yield

    app = FastAPI(title="Upmutok UI", lifespan=lifespan, dependencies=[Depends(protect_workspace)],
                  docs_url=None, redoc_url=None,
                  openapi_url=None, max_body_size=2 * 1024 * 1024)
    app.state.public_origin = configured_origin(public_origin or os.environ.get("WEB_PUBLIC_ORIGIN", "http://127.0.0.1:8010"))
    # The official site always requires a session. Isolated previews may opt in
    # without changing the separate public portal's existing HTTP contract.
    app.state.login_required = (urlsplit(app.state.public_origin).hostname == "officemanlab.com"
                                or os.getenv("WEB_LOGIN_REQUIRED") == "true")
    app.state.local_login_enabled = os.getenv("WEB_LOCAL_LOGIN_ENABLED") == "true"
    app.state.application_status_enabled = os.getenv("WEB_APPLICATION_STATUS_ENABLED") == "true"
    app.state.document_revision_enabled = os.getenv("WEB_DOCUMENT_REVISION_ENABLED") == "true"
    app.state.extended_api_enabled = os.getenv("WEB_EXTENDED_API_ENABLED") == "true"
    if app.state.local_login_enabled and urlsplit(app.state.public_origin).scheme != "https":
        raise ValueError("LOCAL login requires a public HTTPS origin")
    standard = os.getenv("WEB_CANONICAL_PATHS") == "true"
    path = canonical if standard else str
    if standard:
        app.add_middleware(BrowserPaths)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(app.state.public_origin).hostname])
    app.mount(path("/ui/static"), StaticFiles(directory=UI_ROOT / "static"), name="ui-static")

    @app.middleware("http")
    async def identify_request(request, call_next):
        request.scope["scheme"] = urlsplit(app.state.public_origin).scheme
        request.state.request_id = f"web-{uuid4().hex}"
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        if standard:
            for header in ("Location", "HX-Redirect"):
                if header in response.headers:
                    response.headers[header] = clean_location(response.headers[header])
        if not request.url.path.startswith(path("/ui/static/")):
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(ApiFailure)
    async def api_error(request, error):
        if app.state.login_required:
            hx = request.headers.get("HX-Request") == "true"
            accept = request.headers.get("Accept", "")
            form = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            api_request = (hx or "application/json" in accept
                           or request.url.path.startswith((path("/ui/documents/jobs/"), "/ui/account-api/"))
                           or (standard and request.method == "GET" and request.url.path == "/admin/settings/pack")
                           or (request.method not in ("GET", "HEAD") and "text/html" not in accept
                               and form not in ("application/x-www-form-urlencoded", "multipart/form-data")))
            trace = error.trace_id or request.state.request_id
            if error.http_status == 401 and not api_request:
                return RedirectResponse("/login", status_code=303)
            headers = {"Retry-After": "5"} if error.http_status >= 500 else {}
            if api_request and (not hx or error.http_status == 401 or error.code == "SESSION_UNAVAILABLE"):
                if error.http_status == 401:
                    headers["HX-Redirect"] = "/login"
                return JSONResponse({"error": {"code": error.code, "message": error.message, "trace_id": trace}},
                                    status_code=error.http_status, headers=headers)
            if error.http_status >= 500 and not hx:
                return templates.TemplateResponse(request, "session_unavailable.html",
                                                  {"error": error, "trace_id": trace},
                                                  status_code=error.http_status, headers=headers)
        if error.http_status == 401 and app.state.local_login_enabled:
            if (not standard or request.method == "GET") and request.url.path == path("/ui/admin/settings/pack"):
                return JSONResponse({"error": {"code": "UNAUTHENTICATED"}}, status_code=401)
            headers = {"Cache-Control": "private, no-store", "Vary": "HX-Request"}
            if request.headers.get("HX-Request") == "true":
                return Response(status_code=204, headers={**headers, "HX-Redirect": "/login"})
            return RedirectResponse("/login", status_code=303, headers=headers)
        return render(request, "partials/error.html",
                      {"error": error, "trace_id": error.trace_id or request.state.request_id}, error.http_status)

    async def require_account(request: Request) -> tuple[dict, dict]:
        if not app.state.local_login_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        ctx = await page_context(request)
        account = ctx.get("account")
        if ctx.get("authenticated") is not True or not isinstance(account, dict):
            raise ApiFailure(401, "UNAUTHENTICATED", "로그인이 필요합니다.")
        return ctx, account

    async def require_staff(request: Request, allowed_roles: tuple[str, ...]) -> tuple[dict, dict]:
        ctx, account = await require_account(request)
        if str(account.get("role") or "").lower() not in allowed_roles:
            raise ApiFailure(403, "FORBIDDEN", "이 작업을 수행할 권한이 없습니다.")
        return ctx, account

    async def require_reviewer(request: Request) -> tuple[dict, dict]:
        ctx, account = await require_account(request)
        if not ctx["workflow_capabilities"]["can_review"]:
            raise ApiFailure(403, "FORBIDDEN", "문서 검수 권한이 없습니다.")
        return ctx, account

    async def require_upload(request: Request) -> tuple[dict, dict]:
        ctx, account = await require_account(request)
        if not ctx["workflow_capabilities"]["can_upload"]:
            raise ApiFailure(403, "FORBIDDEN", "문서 등록 권한이 없습니다.")
        return ctx, account

    async def require_pending_review_action(request: Request, doc_id: str, version_id: UUID, permission: str):
        require_doc_id(doc_id)
        detail = await call(request, "GET", f"/admin/v1/documents/{quote(doc_id, safe='')}", deadline=10)
        pending = detail.get("pending")
        if detail.get("doc_id") != doc_id or not isinstance(pending, dict) or pending.get("version_id") != str(version_id):
            raise ApiFailure(409, "REVIEW_VERSION_CHANGED", "검수 대상이 변경되었습니다. 목록을 새로고침해 주세요.")
        if pending.get(permission) is not True:
            raise ApiFailure(403, "FORBIDDEN", "이 검수판의 작업 권한을 확인할 수 없습니다.")

    # -----------------------------------------------------------------------
    # Health & Entry
    # -----------------------------------------------------------------------
    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/readyz")
    async def ready(request: Request):
        try:
            if app.state.login_required:
                request.state.account = await verified_session(request)
            await page_context(request)
        except ApiFailure as error:
            # A probe must never follow the interactive login redirect to a 200.
            return JSONResponse({"status": "not_ready"}, status_code=503 if app.state.login_required else error.http_status)
        return {"status": "ok"}

    @app.get("/")
    async def root(request: Request):
        if app.state.login_required:
            return await login(request)
        return RedirectResponse("/ui")

    if not standard:
        @app.get("/ui/")
        async def ui_index():
            return RedirectResponse("/ui")

    async def load_public_portal_data(request: Request) -> dict:
        """Load real D-grade (PUBLIC) documents and public questions using anonymous ACL."""
        extra = {"public_docs": [], "ojt_questions": []}
        docs_res, _ = await optional_api(
            call(request, "POST", "/api/v1/search/documents", anonymous=True, deadline=5,
                 json={"query": "회사 안내 온보딩", "include_benchmark": False, "dept_filter": [], "cursor": None})
        )
        if isinstance(docs_res, dict) and isinstance(docs_res.get("documents"), list):
            extra["public_docs"] = docs_res["documents"]
        ojt_res, _ = await optional_api(call(request, "GET", "/api/v1/ojt/questions", anonymous=True, deadline=3))
        if isinstance(ojt_res, dict) and isinstance(ojt_res.get("questions"), list):
            extra["ojt_questions"] = ojt_res["questions"]
        return extra

    @app.get(path("/ui"), name="ui-home")
    async def home(request: Request):
        ctx = await page_context(request)
        if app.state.local_login_enabled and not ctx.get("authenticated") and app.state.extended_api_enabled:
            ctx.update(await load_public_portal_data(request))
        return render(request, "live.html", ctx)

    if standard:
        @app.get("/profile", name="ui-profile")
        async def profile(request: Request):
            ctx, _ = await require_account(request)
            return render(request, "groupware.html", {**ctx, "profile_open": True})

        @app.get("/profile/security", name="ui-security")
        @app.get("/password/change", name="ui-password-change")
        async def password_change(request: Request):
            await require_account(request)
            if not any(getattr(r, "name", "") == "ui-account-api" for r in app.routes):
                raise ApiFailure(404, "NOT_FOUND", "계정 관리 연동이 필요합니다.")
            return RedirectResponse("/home#change-password", status_code=303)

        @app.get("/chat", name="ui-chat")
        async def chat_page(request: Request):
            ctx, _ = await require_account(request)
            return render(request, "live.html", {**ctx, "chat_mode": True})

        @app.get("/documents", name="ui-documents")
        async def document_list(request: Request):
            await require_account(request)
            return await home(request)

        @app.get("/admin", name="ui-admin")
        async def admin_index(request: Request):
            await require_staff(request, ("admin",))
            return RedirectResponse("/admin/settings", status_code=303)

    @app.get(path("/ui/portal"), name="ui-portal")
    @app.get(path("/ui/guest"), name="ui-guest")
    @app.get("/erp", name="ui-erp")
    async def public_portal(request: Request):
        if app.state.login_required:
            return RedirectResponse("/ui", status_code=303)
        ctx = await page_context(request)
        pub = await load_public_portal_data(request)
        return render(request, "live.html", {
            **ctx,
            **pub,
            "authenticated": False,
            "guest_mode": True,
            "force_public_portal": True,
        })

    # -----------------------------------------------------------------------
    # Auth: Login & Accounts
    # -----------------------------------------------------------------------
    @app.get("/login", name="ui-login")
    async def login(request: Request):
        if app.state.login_required and request.state.account is not None:
            return RedirectResponse("/ui/groupware", status_code=303)
        if not app.state.local_login_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        if app.state.login_required:
            return render(request, "login_entry.html", {"session_expired": bool(request.cookies.get(SESSION_COOKIE))})
        return render(request, "login.html", {"application_status_enabled": app.state.application_status_enabled})

    async def account_for(request: Request, role: str, *, write: bool = False):
        if not app.state.local_login_enabled:
            raise ApiFailure(404, "NOT_FOUND", "페이지를 찾을 수 없습니다.")
        account = (request.state.account if app.state.login_required
                   else await call(request, "GET", "/api/v1/auth/me", deadline=5))
        if account.get("role") != role:
            raise ApiFailure(403, "FORBIDDEN", "이 작업을 수행할 권한이 없습니다.")
        if account.get("account_management_available") is not True:
            raise ApiFailure(404, "NOT_FOUND", "계정관리 기능을 사용할 수 없습니다.")
        if write and account.get("account_writes_enabled") is not True:
            raise ApiFailure(409, "ACCOUNT_POLICY_PENDING", "계정 등록·승인은 활성화 정책 승인 후 사용할 수 있습니다.")
        return account

    async def account_page(request: Request, role: str):
        account = await account_for(request, role)
        applications = []
        departments = {}
        if role == "admin":
            pending = await call(request, "GET", "/api/v1/auth/applications", deadline=5)
            applications = pending.get("applications")
            if not isinstance(applications, list):
                raise invalid_response()
            departments = (await page_context(request))["departments"]
        return render(request, "account-registration.html", {
            "authenticated": True,
            "account": account,
            "account_role": role,
            "account_name": account.get("name"),
            "account_writes_enabled": account.get("account_writes_enabled") is True,
            "applications": applications,
            "departments": departments,
        })

    def has_directory():
        return ((UI_ROOT / "templates" / "_people_center.html").is_file()
                and any(getattr(r, "name", "") == "ui-account-api" for r in app.routes))

    async def account_workspace(request, role):
        await require_staff(request, (role,))
        if not has_directory():
            raise ApiFailure(404, "NOT_FOUND", "계정 관리 연동이 필요합니다.")
        return RedirectResponse("/home?workspace=accounts", status_code=303)

    if standard:
        @app.get("/admin/users", name="ui-admin-users")
        async def users(request: Request):
            return await account_workspace(request, "admin")

        @app.get("/manager/members", name="ui-manager-members")
        @app.get("/manager/accounts", name="ui-manager-accounts")
        async def team_accounts(request: Request):
            return await account_workspace(request, "dept_manager")

    @app.get(path("/account-registration/team"), name="ui-team-registration")
    async def team_registration(request: Request):
        if standard and has_directory():
            return await account_workspace(request, "dept_manager")
        return await account_page(request, "dept_manager")

    @app.get(path("/account-registration/admin"), name="ui-admin-approval")
    async def admin_approval(request: Request):
        if standard and has_directory():
            return await account_workspace(request, "admin")
        return await account_page(request, "admin")

    @app.post(path("/account-registration/team"), name="ui-create-account")
    async def create_account(request: Request):
        check_origin(request)
        await account_for(request, "dept_manager", write=True)
        async with request.form(max_fields=8) as fields:
            data = {"identifier": fields.get("identifier"), "name": fields.get("name")}
        result = await call(request, "POST", "/api/v1/auth/applications", success_status=201,
                            origin=app.state.public_origin, deadline=10, json=data)
        if not all(isinstance(result.get(key), str) and result[key] for key in ("login_id", "initial_password")):
            raise invalid_response()
        response = render(request, "account-receipt.html", {
            "login_id": result["login_id"], "initial_password": result["initial_password"],
        }, 201)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        return response

    @app.post(path("/account-registration/admin/{user_id}/approve"), name="ui-approve-account")
    async def approve_account(request: Request, user_id: UUID):
        check_origin(request)
        await account_for(request, "admin", write=True)
        async with request.form(max_fields=4) as fields:
            data = {"dept_code": fields.get("dept_code"), "role": fields.get("role")}
        await call(request, "POST", f"/api/v1/auth/applications/{user_id}/approve",
                   origin=app.state.public_origin, deadline=10, json=data)
        return RedirectResponse("/account-registration/admin", status_code=303,
                                headers={"Cache-Control": "private, no-store"})

    # -----------------------------------------------------------------------
    # Live Search, Archive Search, AI QA, Feedback, Document Viewer
    # -----------------------------------------------------------------------
    @app.post(path("/ui/search"), name="ui-search")
    @app.post(path("/ui/guest/search"), name="ui-guest-search")
    async def search(request: Request):
        guest_mode = request.scope["route"].name == "ui-guest-search"
        check_origin(request)
        async with request.form(max_fields=32) as fields:
            payload = {
                "query": fields.get("query", ""),
                "include_benchmark": False if guest_mode else (fields.get("include_benchmark") == "true"),
                "dept_filter": [code for code in fields.getlist("dept_filter") if code],
                "cursor": fields.get("cursor"),
            }
            include_archive = False if guest_mode else (fields.get("include_archive") == "true")
        result = await call(request, "POST", "/api/v1/search/documents", anonymous=guest_mode, json=payload)
        if not {"total", "status", "documents", "reference_templates", "reference_cases", "term_cards", "notices"} <= result.keys():
            raise invalid_response()
        archive_hits = []
        archive_error = None
        if include_archive and payload["query"].strip():
            arch_res, archive_error = await optional_api(
                call(request, "POST", "/api/v1/search/archive", json={"query": payload["query"], "limit": 10})
            )
            if isinstance(arch_res, dict) and isinstance(arch_res.get("results"), list):
                archive_hits = arch_res["results"]
        data = {
            "result": result,
            "archive_hits": archive_hits,
            "archive_error": archive_error,
            "include_archive": include_archive,
            "guest_mode": guest_mode,
            **payload,
        }
        if guest_mode:
            data.update(authenticated=False, force_public_portal=True)
        return await render_result(request, "partials/search.html", data)

    @app.post(path("/ui/qa"), name="ui-qa")
    async def qa(request: Request):
        check_origin(request)
        async with request.form(max_fields=11) as fields:
            question = fields.get("question", "")
            payload = {"question": question}
            doc_ids = [value for value in fields.getlist("doc_ids") if value]
            if doc_ids:
                for doc_id in doc_ids:
                    require_doc_id(doc_id)
                payload["doc_ids"] = doc_ids
        result = await call(request, "POST", "/api/v1/qa/answers", json=payload)
        if "status" not in result or "trace_id" not in result:
            raise invalid_response()
        return await render_result(request, "partials/answer.html", {"result": result, "question": question})

    @app.post(path("/ui/feedback"), name="ui-feedback")
    async def submit_feedback(request: Request):
        check_origin(request)
        async with request.form(max_fields=16) as fields:
            fb_type = fields.get("feedback_type", "error_report")
            question = (fields.get("question") or "").strip()
            answer_text = (fields.get("answer") or "").strip() or None
            comment = (fields.get("comment") or "").strip() or None
            cited = [c.strip() for c in fields.getlist("cited_chunk_ids") if c and c.strip()]
        body = {"feedback_type": fb_type, "question": question, "cited_chunk_ids": cited}
        if answer_text:
            body["answer"] = answer_text
        if fb_type != "like" and comment:
            body["comment"] = comment
        res = await call(request, "POST", "/api/v1/feedback", success_status=201,
                         origin=app.state.public_origin, json=body)
        return render(request, "partials/feedback_ack.html", {"feedback": res})

    async def revision_acl(request: Request, ctx: dict, account: dict, doc_id: str) -> dict:
        """Read the authoritative document type and ACL on both display and submission."""
        caps = ctx["workflow_capabilities"]
        denied = ApiFailure(403, "FORBIDDEN", "현재 문서의 유형, 소관 부서와 열람 범위를 확인해 주세요.")
        if not caps["can_upload"] or "new_version" not in caps["allowed_modes"]:
            raise denied
        if not app.state.document_revision_enabled:
            raise ApiFailure(503, "REVISION_UNAVAILABLE", "문서 개정 연동이 준비되지 않았습니다.")
        detail = await call(request, "GET", f"/admin/v1/documents/{quote(doc_id, safe='')}", deadline=10)
        owner, level, acl = detail.get("dept_owner"), detail.get("security_level"), detail.get("allowed_depts")
        doc_type = detail.get("doc_type")
        if (detail.get("doc_id") != doc_id or not isinstance(owner, str) or not DEPT_CODE_RE.fullmatch(owner)
                or not isinstance(doc_type, str) or doc_type not in caps["allowed_doc_types"]
                or owner not in ctx["departments"] or owner in ("PUBLIC", "ALL_EMP", "ALL")
                or (caps["own_dept_only"] and owner != (account.get("dept_code") or ctx.get("account_dept")))
                or level not in caps["allowed_security_levels"] or not isinstance(acl, list) or not acl
                or any(not isinstance(d, str) or not DEPT_CODE_RE.fullmatch(d) for d in acl)
                or len(set(acl)) != len(acl)):
            raise denied
        scope = {"C": {"ALL_EMP"}, "D": {"PUBLIC"}}.get(level)
        if scope is None:
            scope = set(ctx["departments"]) - {"ALL", "ALL_EMP", "PUBLIC"}
        if not set(acl) <= scope:
            raise denied
        return {"owner": owner, "level": level, "departments": acl, "doc_type": doc_type}

    @app.get(path("/ui/documents/new"), name="ui-doc-compose")
    async def doc_compose_page(
        request: Request,
        mode: str = "new",
        doc_id: str | None = None,
        job_id: UUID | None = None,
    ):
        ctx, account = await require_account(request)
        if doc_id is not None:
            require_doc_id(doc_id)
        if mode not in ("new", "new_version") or (mode == "new_version" and not doc_id):
            raise ApiFailure(422, "VALIDATION_FAILED", "문서 작성 방식을 확인해 주세요.")
        can_upload = ctx["workflow_capabilities"]["can_upload"]
        revision = await revision_acl(request, ctx, account, doc_id) if mode == "new_version" else None
        pipe_ready = False
        if can_upload and app.state.pipe_api is not None:
            health, _ = await optional_api(
                call_pipe(request, "GET", "/healthz", deadline=3, anonymous=True)
            )
            pipe_ready = health is not None and health.get("status") == "ok"
        job_status = None
        job_error = None
        if job_id:
            if not can_upload:
                raise ApiFailure(403, "FORBIDDEN", "문서 등록 권한이 없습니다.")
            job_status, job_error = await optional_api(
                call_pipe(request, "GET", f"/admin/v1/ingestion/uploads/{job_id}", deadline=10)
            )
            if job_error and job_error.http_status == 401:
                raise job_error
        return render(request, "compose.html", {
            **ctx,
            "pipe_ready": pipe_ready,
            "compose_mode": "new_version" if mode == "new_version" else "new",
            "target_doc_id": doc_id or "",
            "revision": revision,
            "job_status": job_status,
            "job_error": job_error,
            "forget_job": job_id if job_error and job_error.http_status in (403, 404) else None,
        })

    @app.post(path("/ui/documents/upload"), name="ui-doc-upload")
    async def doc_upload(request: Request):
        check_origin(request, allow_multipart=True)
        ctx, account = await require_upload(request)
        caps = ctx["workflow_capabilities"]
        async with request.form(max_fields=32) as form:
            submit_kind = str(form.get("submit_kind") or "compose")
            mode = str(form.get("mode") or "new")
            doc_id = str(form.get("doc_id") or "").strip()
            title = str(form.get("title") or "").strip()
            body_text = str(form.get("body") or "").strip()
            doc_type = str(form.get("doc_type") or "ojt_guide").strip()
            dept_owner = str(form.get("dept_owner") or "").strip()
            requested = [code.strip() for field in form.getlist("allowed_depts") for code in str(field).split(",")]
            if requested == ["ALL"]:
                requested = ["ALL_EMP"]
            allowed_depts = ",".join(requested)
            security_level = str(form.get("security_level") or "C").strip().upper()
            if doc_id or mode == "new_version":
                require_doc_id(doc_id)
            if (mode not in caps["allowed_modes"] or doc_type not in caps["allowed_doc_types"]
                    or security_level not in caps["allowed_security_levels"]):
                raise ApiFailure(403, "FORBIDDEN", "현재 계정에서 허용된 문서 등록 범위를 확인해 주세요.")
            if not DEPT_CODE_RE.fullmatch(dept_owner) or not allowed_depts:
                raise ApiFailure(422, "VALIDATION_FAILED", "문서 소관 부서와 열람 범위를 선택해 주세요.")
            if caps["own_dept_only"] and dept_owner != (account.get("dept_code") or ctx.get("account_dept")):
                raise ApiFailure(403, "FORBIDDEN", "소관 부서 문서만 등록할 수 있습니다.")
            allowed_scope = {"C": {"ALL_EMP"}, "D": {"PUBLIC"}}.get(security_level)
            if allowed_scope is None:
                allowed_scope = ({dept_owner} if caps["own_dept_only"] else set(ctx["departments"])) - {"ALL_EMP", "PUBLIC"}
            if mode == "new_version":
                current = await revision_acl(request, ctx, account, doc_id)
                if form.getlist("doc_type") != [current["doc_type"]]:
                    raise ApiFailure(403, "FORBIDDEN", "개정 시 기존 문서 유형을 유지해 주세요.")
                expected = current["departments"]
                if (dept_owner != current["owner"] or security_level != current["level"]
                        or len(requested) != len(expected) or set(requested) != set(expected)):
                    raise ApiFailure(403, "FORBIDDEN", "개정 시 기존 소관 부서와 보안 수준, 열람 범위를 유지해 주세요.")
                allowed_depts = ",".join(expected)
            elif allowed_depts not in allowed_scope:
                raise ApiFailure(403, "FORBIDDEN", "보안 수준에 허용된 열람 범위를 선택해 주세요.")
            effective_from = str(form.get("effective_from") or date.today().isoformat()).strip()
            effective_to = str(form.get("effective_to") or "").strip()
            chapter_id = str(form.get("chapter_id") or "CH-01").strip()
            chapter_name = str(form.get("chapter_name") or title or "일반 문서").strip()
            knowledge_pack = str(form.get("knowledge_pack") or "it_service").strip()
            reason = str(form.get("reason") or "").strip()[:200]
            uploaded = form.get("file")

            if submit_kind == "file" and isinstance(uploaded, UploadFile) and uploaded.filename:
                file_bytes = await uploaded.read()
                filename = uploaded.filename
            else:
                if not title or not body_text:
                    raise ApiFailure(422, "VALIDATION_FAILED", "문서 제목과 본문을 모두 입력해 주세요.")
                file_bytes = f"# {title}\n\n{body_text}\n".encode("utf-8")
                filename = f"{doc_id or 'document'}.md"

        source_tier = "1" if doc_type in ("official_policy", "ojt_guide") else "2"
        data_fields = {
            "mode": mode,
            "title": title,
            "doc_type": doc_type,
            "source_tier": source_tier,
            "knowledge_pack": knowledge_pack,
            "chapter_id": chapter_id,
            "chapter_name": chapter_name,
            "dept_owner": dept_owner,
            "allowed_depts": allowed_depts,
            "security_level": security_level,
            "effective_from": effective_from,
            "reason": reason,
        }
        if doc_id:
            data_fields["doc_id"] = doc_id
        if effective_to:
            data_fields["effective_to"] = effective_to

        result = await call_pipe(
            request,
            "POST",
            "/admin/v1/ingestion/uploads",
            success_status=202,
            origin=app.state.public_origin,
            deadline=30,
            data=data_fields,
            files={"file": (filename, file_bytes, "text/markdown; charset=utf-8")},
        )
        if request.headers.get("HX-Request") == "true":
            return render(request, "partials/upload_job.html", {"job": result})
        return RedirectResponse(f"/ui/documents/new?job_id={quote(str(result.get('job_id', '')), safe='')}", status_code=303)

    @app.get(path("/ui/documents/jobs/{job_id}"), name="ui-doc-job-status")
    async def doc_job_status(request: Request, job_id: UUID):
        await require_upload(request)
        result = await call_pipe(request, "GET", f"/admin/v1/ingestion/uploads/{job_id}", deadline=10)
        if request.headers.get("HX-Request") == "true":
            return render(request, "partials/upload_job.html", {"job": result})
        return JSONResponse(result, headers={"Cache-Control": "private, no-store"})

    @app.get(path("/ui/documents/{doc_id}"), name="ui-document")
    @app.get(path("/ui/guest/documents/{doc_id}"), name="ui-guest-document")
    async def document(request: Request, doc_id: Annotated[str, RoutePath(min_length=1, max_length=64)],
                       doc_version: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
                       chunk_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None):
        guest_mode = request.scope["route"].name == "ui-guest-document"
        require_doc_id(doc_id)
        if "version_tag" in request.query_params:
            raise ApiFailure(422, "VALIDATION_FAILED", "문서 주소를 확인해 주세요.")
        params = {key: value for key, value in (("doc_version", doc_version), ("chunk_id", chunk_id)) if value is not None}
        result = await call(request, "GET", f"/api/v1/documents/{quote(doc_id, safe='')}", anonymous=guest_mode, params=params)
        body, location = result.get("body"), result.get("location")
        if not isinstance(body, str) or (location is not None and not isinstance(location, dict)):
            raise invalid_response()
        match = location.get("text") if location and location.get("found") else None
        highlight = body.partition(match) if isinstance(match, str) and match and match in body else None
        data = {"document": result, "highlight": highlight, "guest_mode": guest_mode}
        if guest_mode:
            data.update(authenticated=False, force_public_portal=True)
        return await render_result(request, "partials/document.html", data)

    # -----------------------------------------------------------------------
    # Department Manager Workspace (부서 관리: 대시보드 | 부서 문서 | 팀원 등록)
    # -----------------------------------------------------------------------
    @app.get(path("/ui/manager"), name="ui-manager-dashboard")
    async def manager_dashboard(request: Request):
        ctx, _ = await require_staff(request, ("dept_manager", "admin"))
        dept = ctx.get("account_dept")
        params = {"view": "all"}
        if dept:
            params["dept_owner"] = dept
        docs_res, docs_err = await optional_api(call(request, "GET", "/admin/v1/documents", params=params, deadline=10))
        ojt_res, ojt_err = await optional_api(call(request, "GET", "/api/v1/ojt/questions", deadline=5))
        docs = docs_res.get("documents", []) if isinstance(docs_res, dict) else []
        review_docs = [d for d in docs if d.get("pending") or d.get("state") == "review_new"]
        return render(request, "manager.html", {
            **ctx,
            "active_subtab": "dashboard",
            "docs": docs,
            "review_docs": review_docs,
            "docs_error": docs_err,
            "ojt_questions": (ojt_res or {}).get("questions", []),
            "ojt_error": ojt_err,
        })

    @app.get(path("/ui/manager/docs"), name="ui-manager-docs")
    async def manager_docs(request: Request, view: str = "all", q: str = ""):
        ctx, _ = await require_staff(request, ("dept_manager", "admin"))
        if view not in ("review", "draft", "expiring", "unverified", "all"):
            view = "all"
        params = {"view": view}
        if ctx.get("account_dept"):
            params["dept_owner"] = ctx["account_dept"]
        if q.strip():
            params["q"] = q.strip()[:100]
        docs_res, docs_err = await optional_api(call(request, "GET", "/admin/v1/documents", params=params, deadline=10))
        docs = docs_res.get("documents", []) if isinstance(docs_res, dict) else []
        return render(request, "manager.html", {
            **ctx,
            "active_subtab": "docs",
            "docs": docs,
            "docs_view": view,
            "docs_query": q,
            "docs_error": docs_err,
        })

    @app.post(path("/ui/manager/ojt-questions"), name="ui-manager-ojt-save")
    async def manager_ojt_save(request: Request):
        check_origin(request)
        ctx, _ = await require_staff(request, ("dept_manager", "admin"))
        async with request.form(max_fields=12) as fields:
            dept_code = (fields.get("dept_code") or ctx.get("account_dept") or "").strip()
            raw_lines = [line.strip() for line in (fields.get("questions") or "").splitlines() if line.strip()]
        if not DEPT_CODE_RE.fullmatch(dept_code):
            raise ApiFailure(422, "VALIDATION_FAILED", "부서 코드를 확인해 주세요.")
        await call(request, "PUT", f"/admin/v1/departments/{quote(dept_code, safe='')}/ojt-questions",
                   origin=app.state.public_origin, json={"questions": raw_lines[:3]})
        return RedirectResponse("/ui/manager?ojt=saved", status_code=303)

    # -----------------------------------------------------------------------
    # Enterprise Admin Console (문서 관리·검수 | 피드백·계정·OJT | 시스템 설정)
    # -----------------------------------------------------------------------
    @app.get(path("/ui/admin/documents"), name="ui-admin-documents")
    async def admin_documents_page(request: Request, view: str = "review", q: str = "", selected: str = ""):
        ctx, account = await require_reviewer(request)
        role_key = str((account or {}).get("role") or "").lower()
        designated_only = app.state.local_login_enabled and role_key not in ("admin", "dept_manager")
        if designated_only or view not in ("review", "draft", "expiring", "unverified", "all"):
            view = "review"
        params = {"view": view}
        if q.strip():
            params["q"] = q.strip()[:100]
        docs_res, docs_err = await optional_api(call(request, "GET", "/admin/v1/documents", params=params, deadline=10))
        docs = docs_res.get("documents", []) if isinstance(docs_res, dict) else []
        docs = [row for row in docs if isinstance(row, dict) and valid_doc_id(row.get("doc_id"))] if isinstance(docs, list) else []
        if selected:
            require_doc_id(selected)
        target_id = selected or (docs[0]["doc_id"] if docs else "")
        detail = None
        diff_data = None
        detail_err = None
        if target_id:
            detail, detail_err = await optional_api(
                call(request, "GET", f"/admin/v1/documents/{quote(target_id, safe='')}", deadline=10)
            )
            pending = detail.get("pending") if isinstance(detail, dict) else None
            if pending is not None:
                try:
                    version_id = UUID(str(pending["version_id"]))
                except (KeyError, TypeError, ValueError):
                    raise invalid_response() from None
                diff_data, _ = await optional_api(
                    call(request, "GET", f"/admin/v1/documents/{quote(target_id, safe='')}/versions/{version_id}/diff", deadline=10)
                )
        return render(request, "admin_documents.html", {
            **ctx,
            "docs": docs,
            "docs_view": view,
            "docs_query": q,
            "docs_error": docs_err,
            "selected_id": target_id,
            "detail": detail,
            "detail_error": detail_err,
            "diff": diff_data,
        })

    @app.post(path("/ui/admin/documents/{doc_id}/versions/{version_id}/approve"), name="ui-admin-doc-approve")
    async def admin_doc_approve(request: Request, doc_id: str, version_id: UUID):
        check_origin(request)
        await require_reviewer(request)
        await require_pending_review_action(request, doc_id, version_id, "can_approve")
        async with request.form(max_fields=4) as fields:
            reason = (fields.get("reason") or "").strip() or None
        await call(request, "POST", f"/admin/v1/documents/{quote(doc_id, safe='')}/versions/{version_id}/approve",
                   success_status=(200, 202), origin=app.state.public_origin,
                   json={"reason": reason} if reason else {})
        return RedirectResponse(f"/ui/admin/documents?selected={quote(doc_id, safe='')}", status_code=303)

    @app.post(path("/ui/admin/documents/{doc_id}/versions/{version_id}/reject"), name="ui-admin-doc-reject")
    async def admin_doc_reject(request: Request, doc_id: str, version_id: UUID):
        check_origin(request)
        await require_reviewer(request)
        await require_pending_review_action(request, doc_id, version_id, "can_reject")
        async with request.form(max_fields=4) as fields:
            reason = (fields.get("reason") or "").strip()
        if not reason:
            raise ApiFailure(422, "VALIDATION_FAILED", "반려 사유를 입력해 주세요.")
        await call(request, "POST", f"/admin/v1/documents/{quote(doc_id, safe='')}/versions/{version_id}/reject",
                   origin=app.state.public_origin, json={"reason": reason})
        return RedirectResponse(f"/ui/admin/documents?selected={quote(doc_id, safe='')}", status_code=303)

    @app.post(path("/ui/admin/documents/{doc_id}/acl"), name="ui-admin-doc-acl")
    async def admin_doc_acl(request: Request, doc_id: str):
        check_origin(request)
        await require_staff(request, ("admin", "dept_manager"))
        require_doc_id(doc_id)
        async with request.form(max_fields=12) as fields:
            sec = (fields.get("security_level") or "").strip().upper() or None
            allowed = [d.strip() for d in fields.getlist("allowed_depts") if d and d.strip()]
            dept_owner = (fields.get("dept_owner") or "").strip() or None
            reason = (fields.get("reason") or "").strip() or None
            next_url = str(fields.get("next") or "/ui/admin/documents")
        payload = {}
        if (sec and sec not in SAFE_SECURITY_LEVELS) or any(not DEPT_CODE_RE.fullmatch(d) for d in allowed):
            raise ApiFailure(422, "VALIDATION_FAILED", "문서 권한 값을 확인해 주세요.")
        if sec in SAFE_SECURITY_LEVELS:
            payload["security_level"] = sec
        if allowed:
            payload["allowed_depts"] = allowed
        if dept_owner:
            payload["dept_owner"] = dept_owner
        if reason:
            payload["reason"] = reason
        if not any(key in payload for key in ("security_level", "allowed_depts", "dept_owner")):
            raise ApiFailure(422, "VALIDATION_FAILED", "변경할 문서 권한을 입력해 주세요.")
        await call(request, "PATCH", f"/admin/v1/documents/{quote(doc_id, safe='')}/acl",
                   origin=app.state.public_origin, json=payload)
        return RedirectResponse(document_return_url(next_url, "/ui/admin/documents", standard=standard), status_code=303)

    @app.post(path("/ui/admin/documents/{doc_id}/unpublish"), name="ui-admin-doc-unpublish")
    async def admin_doc_unpublish(request: Request, doc_id: str):
        check_origin(request)
        await require_staff(request, ("admin", "dept_manager"))
        require_doc_id(doc_id)
        async with request.form(max_fields=4) as fields:
            reason = (fields.get("reason") or "").strip()
            next_url = str(fields.get("next") or "/ui/admin/documents")
        if not reason:
            raise ApiFailure(422, "VALIDATION_FAILED", "문서 내리기 사유를 입력해 주세요.")
        await call(request, "POST", f"/admin/v1/documents/{quote(doc_id, safe='')}/unpublish",
                   origin=app.state.public_origin, json={"reason": reason})
        return RedirectResponse(document_return_url(next_url, "/ui/admin/documents", standard=standard), status_code=303)

    @app.post(path("/ui/admin/documents/{doc_id}/verify"), name="ui-admin-doc-verify")
    async def admin_doc_verify(request: Request, doc_id: str):
        check_origin(request)
        await require_staff(request, ("admin", "dept_manager"))
        require_doc_id(doc_id)
        async with request.form(max_fields=4) as fields:
            reason = (fields.get("reason") or "").strip() or None
            next_url = str(fields.get("next") or "/ui/manager/docs")
        await call(request, "POST", f"/admin/v1/documents/{quote(doc_id, safe='')}/verify",
                   origin=app.state.public_origin, json={"reason": reason} if reason else {})
        return RedirectResponse(document_return_url(next_url, "/ui/manager/docs", standard=standard), status_code=303)

    @app.get(path("/ui/admin/feedback"), name="ui-admin-feedback")
    async def admin_feedback_page(request: Request, status: str = "open,in_review", golden: bool = False):
        ctx, _ = await require_staff(request, ("admin", "dept_manager"))
        params = {"status": status, "golden": "true" if golden else "false"}
        fb_res, fb_err = await optional_api(call(request, "GET", "/admin/v1/feedback", params=params, deadline=10))
        items = fb_res.get("feedback", []) if isinstance(fb_res, dict) else []
        return render(request, "admin_ops.html", {
            **ctx,
            "active_subtab": "feedback",
            "feedback_items": items,
            "feedback_status": status,
            "feedback_golden": golden,
            "ops_error": fb_err,
        })

    @app.get(path("/ui/admin/ojt"), name="ui-admin-ojt")
    async def admin_ojt_page(request: Request):
        ctx, _ = await require_staff(request, ("admin",))
        ojt_res, ojt_err = await optional_api(call(request, "GET", "/api/v1/ojt/questions", deadline=5))
        return render(request, "admin_ops.html", {
            **ctx,
            "active_subtab": "ojt",
            "public_questions": (ojt_res or {}).get("questions", []),
            "ops_error": ojt_err,
        })

    @app.post(path("/ui/admin/ojt/public"), name="ui-admin-ojt-public-save")
    async def admin_ojt_public_save(request: Request):
        check_origin(request)
        await require_staff(request, ("admin",))
        async with request.form(max_fields=8) as fields:
            lines = [line.strip() for line in (fields.get("questions") or "").splitlines() if line.strip()]
        await call(request, "PUT", "/admin/v1/ojt/public-questions",
                   origin=app.state.public_origin, json={"questions": lines[:3]})
        return RedirectResponse("/ui/admin/ojt?saved=public", status_code=303)

    @app.post(path("/ui/admin/ojt/department"), name="ui-admin-ojt-dept-save")
    async def admin_ojt_dept_save(request: Request):
        check_origin(request)
        await require_staff(request, ("admin", "dept_manager"))
        async with request.form(max_fields=8) as fields:
            dept_code = (fields.get("dept_code") or "").strip()
            lines = [line.strip() for line in (fields.get("questions") or "").splitlines() if line.strip()]
        if not DEPT_CODE_RE.fullmatch(dept_code):
            raise ApiFailure(422, "VALIDATION_FAILED", "부서 코드를 확인해 주세요.")
        await call(request, "PUT", f"/admin/v1/departments/{quote(dept_code, safe='')}/ojt-questions",
                   origin=app.state.public_origin, json={"questions": lines[:3]})
        return RedirectResponse("/ui/admin/ojt?saved=dept", status_code=303)

    # One use per rendered form, including double submissions before the first APP reply.
    pack_forms = {}

    @app.get(path("/ui/admin/settings"), name="ui-admin-settings")
    async def admin_settings_page(request: Request):
        ctx, _ = await require_staff(request, ("admin",))
        packs_res, packs_err = await optional_api(call(request, "GET", "/admin/v1/packs", deadline=10))
        nonce = None
        session = request.cookies.get(SESSION_COOKIE)
        sync = packs_res.get("sync_details") if packs_res else None
        if (isinstance(sync, dict) and packs_res.get("status") == "synced"
                and sync.get("app") == sync.get("pipe") == "synced"
                and session and app.state.public_origin.startswith("https://")):
            now = monotonic()
            for key in list(pack_forms):
                if pack_forms[key][0] <= now:
                    del pack_forms[key]
            if len(pack_forms) < 1024:
                nonce = secrets.token_urlsafe(32)
                pack_forms[nonce] = (now + 300, sha256(session.encode()).digest())
        return render(request, "admin_settings.html", {
            **ctx,
            "pack_nonce": nonce,
            "packs": packs_res,
            "packs_error": packs_err,
        })

    @app.get(path("/ui/admin/settings/pack"), name="ui-admin-pack-status")
    async def admin_pack_status(request: Request):
        # APP rechecks the current session and ADMIN role on every read.
        if not app.state.local_login_enabled or not request.cookies.get(SESSION_COOKIE):
            raise ApiFailure(403, "ROLE_REQUIRED", "관리자 로그인이 필요합니다.")
        result = await call(request, "GET", "/admin/v1/packs", deadline=3)
        return JSONResponse({key: result.get(key) for key in ("active_pack", "status", "sync_details")})

    @app.post(path("/ui/admin/settings/pack"), name="ui-admin-pack-switch")
    async def admin_pack_switch(request: Request):
        check_origin(request)
        await require_staff(request, ("admin",))
        denied = ApiFailure(403, "REAUTH_REQUIRED", "설정을 새로고침하고 관리자 비밀번호를 확인해 주세요.")
        async with request.form(max_fields=4) as fields:
            if len(fields.multi_items()) != len(fields) or set(fields) - {"nonce", "password", "active_pack", "reason"}:
                raise denied
            entry = pack_forms.pop(fields.get("nonce"), None)
            session = request.cookies.get(SESSION_COOKIE)
            password = fields.get("password")
            if (not entry or entry[0] <= monotonic() or not session or not password
                    or entry[1] != sha256(session.encode()).digest() or len(password.encode()) > 72):
                raise denied
            change = {"active_pack": fields.get("active_pack"), "reason": fields.get("reason") or None}
        try:
            verified = await call(request, "POST", "/admin/v1/packs/reauth", origin=app.state.public_origin,
                                  json={"change": change, "password": password}, deadline=10)
        except ApiFailure as exc:
            if exc.http_status == 401 and exc.code == "UNAUTHENTICATED":
                raise
            if exc.http_status in (400, 401, 403, 422):
                raise denied from None
            raise
        ticket = verified.get("grant")
        if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
            raise denied
        try:
            result = await call(request, "PUT", "/admin/v1/packs/active", origin=app.state.public_origin,
                                pack_grant=ticket, json=change)
        except ApiFailure as exc:
            if exc.http_status != 409:
                raise
            # Only the three fixed gate messages may cross this boundary.
            safe = {
                "최근 검증 기준을 충족한 평가 결과가 없어 강제 전환 사유가 필요합니다.",
                "검증 게이트 강제 모드에서는 평가 기준을 충족하지 못한 팩으로 전환할 수 없습니다.",
                "보안 검증(ACL 누수 또는 법령 혼입)에 위반된 팩으로는 전환할 수 없습니다.",
            }
            message = exc.message if exc.message in safe else "전환 조건이 충족되지 않아 변경하지 않았습니다."
            return JSONResponse({"message": message}, status_code=409)
        payload = {key: result.get(key) for key in ("active_pack", "status", "sync_details")}
        if isinstance(result.get("warnings"), list) and "WARN:PII_IN_REASON" in result["warnings"]:
            payload["warnings"] = ["WARN:PII_IN_REASON"]
        return JSONResponse(payload)

    # -----------------------------------------------------------------------
    # External Groupware Embed (Live rag_api-connected floating widget!)
    # -----------------------------------------------------------------------
    @app.get(path("/ui/groupware"), name="ui-groupware")
    async def groupware(request: Request):
        if app.state.login_required:
            ctx, _ = await require_account(request)
            return render(request, "groupware.html", ctx)
        ctx, _ = await optional_api(page_context(request))
        return render(request, "groupware.html", ctx or {})

    return app


app = create_app()
