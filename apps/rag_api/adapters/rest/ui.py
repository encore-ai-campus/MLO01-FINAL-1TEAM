"""업무톡 화면과 htmx 조각. 검색, QA, 원문 권한은 기존 API 판정을 따른다."""
from pathlib import Path as FilesystemPath
from typing import Annotated

from fastapi import APIRouter, FastAPI, Path, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.routing import NoMatchFound

from rag_api.adapters.rest.routes import Ctx, get_document, qa_answers, search_documents
from rag_api.auth.context import require_active
from rag_api.contracts.common import ApiError, PgText, trace_id
from rag_api.contracts.qa import QARequest
from rag_api.contracts.search import SearchRequest

UI_ROOT = FilesystemPath(__file__).resolve().parents[3] / "ui"
templates = Jinja2Templates(directory=UI_ROOT / "templates")


def session_urls(request: Request) -> dict[str, str]:
    try:
        urls = {key: request.url_for(name).path for key, name in
                (("login", "page"), ("me", "me"), ("logout", "logout"))}
    except NoMatchFound:
        return {}
    for key, name in (("team_registration", "account-registration-team"),
                      ("admin_registration", "account-registration-admin")):
        try:
            urls[key] = request.url_for(name).path
        except NoMatchFound:
            continue
    return urls


def render(request: Request, name: str, data: dict | None = None, status_code: int = 200):
    partial = request.headers.get("HX-Request") == "true" and name.startswith("partials/")
    context = {"fragment": name, "departments": getattr(request.app.state, "departments", {}),
               "session_urls": session_urls(request), **(data or {})}
    headers = {"Cache-Control": "private, no-store", "Vary": "HX-Request"}
    if partial:
        headers["X-Upmutok-Fragment"] = "true"
    elif name.startswith("partials/"):
        name = "live.html"
    return templates.TemplateResponse(request, name, context, status_code=status_code, headers=headers)


def login_redirect(request: Request) -> Response | None:
    login_url = session_urls(request).get("login")
    if not login_url:
        return None
    headers = {"Cache-Control": "no-store"}
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=204, headers={**headers, "HX-Redirect": login_url})
    return RedirectResponse(login_url, status_code=303, headers=headers)


class UIRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except ApiError as exc:
                if exc.http_status == 401:
                    redirect = login_redirect(request)
                    if redirect is not None:
                        return redirect
                raise

        return handle


router = APIRouter(prefix="/ui", include_in_schema=False, default_response_class=HTMLResponse,
                   route_class=UIRoute)


def error_panel(request: Request, exc: ApiError):
    if exc.http_status == 401:
        redirect = login_redirect(request)
        if redirect is not None:
            return redirect
    return render(request, "partials/error.html",
                  {"error": exc, "trace_id": trace_id(request)}, exc.http_status)


@router.get("", name="ui-home")
async def home(request: Request, ctx: Ctx):
    return render(request, "live.html", {"account_dept": ctx.dept_code})


@router.get("/demo", name="ui-demo")
async def demo(request: Request):
    return render(request, "demo.html")


@router.post("/search", name="ui-search")
async def search_panel(request: Request, ctx: Ctx):
    try:
        ctx = await require_active(ctx)
        async with request.form() as fields:
            body = SearchRequest(
                query=fields.get("query", ""),
                dept_filter=[code for code in fields.getlist("dept_filter") if code],
                include_benchmark=fields.get("include_benchmark") == "true",
                cursor=fields.get("cursor"),
            )
        result = await search_documents(body, request, ctx)
    except ValidationError:
        return error_panel(request, ApiError(422, "VALIDATION_FAILED", "검색어를 확인해 주세요."))
    except ApiError as exc:
        return error_panel(request, exc)
    return render(request, "partials/search.html", {"result": result, "query": body.query,
                                                   "include_benchmark": body.include_benchmark,
                                                   "dept_filter": body.dept_filter, "account_dept": ctx.dept_code})


@router.post("/qa", name="ui-qa")
async def qa_panel(request: Request, ctx: Ctx):
    try:
        ctx = await require_active(ctx)
        async with request.form() as fields:
            body = QARequest(
                question=fields.get("question", ""),
                doc_ids=[doc_id for doc_id in fields.getlist("doc_ids") if doc_id],
            )
        result = await qa_answers(body, request, ctx)
    except ValidationError:
        return error_panel(request, ApiError(422, "VALIDATION_FAILED", "질문을 확인해 주세요."))
    except ApiError as exc:
        return error_panel(request, exc)
    return render(request, "partials/answer.html", {"result": result, "question": body.question})


@router.get("/documents/{doc_id}", name="ui-document")
async def document_panel(
    request: Request,
    response: Response,
    ctx: Ctx,
    doc_id: Annotated[PgText, Path(min_length=1, max_length=64)],
    doc_version: Annotated[PgText, Query(min_length=1, max_length=32)] | None = None,
    chunk_id: Annotated[PgText, Query(min_length=1, max_length=128)] | None = None,
):
    try:
        ctx = await require_active(ctx)
        result = await get_document(request, response, ctx, doc_id, doc_version, chunk_id)
    except ApiError as exc:
        return error_panel(request, exc)
    match = result.location.text if result.location and result.location.found else None
    highlight = result.body.partition(match) if match and match in result.body else None
    return render(request, "partials/document.html", {"document": result, "highlight": highlight})


async def landing_page(request: Request) -> RedirectResponse:
    return RedirectResponse(request.url_for("ui-home").path, status_code=303,
                            headers={"Cache-Control": "no-store"})


def mount_ui(app: FastAPI) -> None:
    if not any(getattr(route, "path", None) == "/" and "GET" in (getattr(route, "methods", None) or ())
               for route in app.routes):
        app.add_api_route("/", landing_page, methods=["GET"], include_in_schema=False)
    app.mount("/ui/static", StaticFiles(directory=UI_ROOT / "static"), name="ui-static")
    app.include_router(router)
