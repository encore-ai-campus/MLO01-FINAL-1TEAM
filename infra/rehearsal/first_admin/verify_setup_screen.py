"""PC-only offline acceptance fixture. No listener, issuance, account or session.

Run with the reviewed password-setup assets from 08efa8c4 and tests/unit
on the import path. Do not mount this harness in WEB or APP.
"""
import logging
import os
import secrets
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

import password_setup as setup
from rag_api.auth.first_admin_gate import EnrollmentBlocked, check_locked
from test_first_admin_gate import Source

ORIGIN = "https://review.invalid"
ROOT = Path(__file__).resolve().parents[3] / "apps/ui"
DRAFT = Path(setup.__file__).resolve().parent
PATH = "/password-setup"
ASSETS = {
    "js/password-setup.js": DRAFT,
    "css/password-setup.css": DRAFT,
    "css/upmutok.css": ROOT,
    "images/question-desk-favicon.png": ROOT,
}


def fixture(source):
    calls = []
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=[DRAFT / "templates", ROOT / "templates"])
    app.state.public_origin = ORIGIN
    app.state.local_login_enabled = True
    app.state.login_required = True

    def denied(*args, **kwargs):
        raise AssertionError("No issuance or account API in review")

    def render(request, name, data, status):
        return templates.TemplateResponse(request, name, data, status_code=status)

    @app.exception_handler(setup.ApiFailure)
    async def refused(request, error):
        return JSONResponse({}, status_code=error.http_status, headers=setup.PRIVATE_HEADERS)

    setup.install(app, render, denied, denied)
    # Include just the reviewed consumer methods. No staff or issuance endpoints.
    app.router.routes[:] = [r for r in app.routes if r.name in ("ui-password-setup", "ui-consume-setup")]

    @app.get("/ui/static/{path:path}", name="ui-static")
    async def asset(path: str):
        from fastapi.responses import FileResponse, Response
        if path not in ASSETS:
            return Response(status_code=404)
        return FileResponse(ASSETS[path] / "static" / path)

    async def upstream(req):
        import json
        assert req.headers["origin"] == ORIGIN
        assert "cookie" not in req.headers and "authorization" not in req.headers
        assert req.method == "POST" and not req.url.query
        action = req.url.path.removeprefix(setup.SETUP_API + "/")
        assert action in ("verify", "complete")
        calls.append(action)
        data = json.loads(req.content)
        required = {"token"} if action == "verify" else {"token", "password", "confirmation"}
        assert set(data) == required
        try:
            await check_locked(source, action, sha256(data["token"].encode()).digest())
        except EnrollmentBlocked:
            return httpx.Response(200, json={"status": "invalid"})
        if action == "verify":
            return httpx.Response(200, json={"status": "valid", "login_id": "Synthetic",
                                             "min_length": source.binding.minimum_length})
        assert data["password"] == data["confirmation"]
        # The final response is simulated. No consumer, issuer, hash storage or DB.
        source.current = replace(source.current, unused=False)
        return httpx.Response(200, json={"status": "completed"})

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        request.state.request_id = str(uuid4())
        if request.url.query or request.url.path not in (
            PATH, PATH + "/verify", PATH + "/complete"
        ) and not request.url.path.startswith("/ui/static/"):
            return JSONResponse({}, status_code=404)
        response = await call_next(request)
        assert "set-cookie" not in response.headers
        return response

    app.state.api = httpx.AsyncClient(base_url="https://api.invalid", transport=httpx.MockTransport(upstream))
    return app, calls


def exercise(browser, kind):
    source = None if kind == "blocked" else Source()
    marker = secrets.token_urlsafe(32)  # random browser input, has no issuer or account
    if source is not None:
        source.proof = sha256(marker.encode()).digest()
        source.current = replace(source.current, proof_digest=source.proof)
    app, calls = fixture(source)
    context = browser.new_context(service_workers="block", viewport={"width": 1440, "height": 900})
    unexpected = []
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as http:
        assert http.post(PATH + "/verify", headers={"Origin": "https://other.invalid"}, json={}).status_code == 403
        assert http.get("/account-registration/password-setup").status_code == 404
        assert http.get("/ui/groupware").status_code == 404
        assert http.get(PATH + "?unexpected=1").status_code == 404
        assert not calls
        def respond(route):
            req = route.request
            url = urlsplit(req.url)
            if (not req.url.startswith(ORIGIN+"/") or marker in req.url or marker in str(req.headers)
                    or req.method not in ("GET", "POST")):
                unexpected.append(True)
                return route.abort()
            if url.path == "/login":
                assert kind == "complete" and url.query == "setup=complete"
                return route.fulfill(content_type="text/html", body="<main>Login</main>")
            headers = {k: v for k, v in req.headers.items() if k in ("origin", "content-type")}
            res = http.request(req.method, url.path, headers=headers, content=req.post_data_buffer)
            if url.path.startswith(PATH):
                print(kind, req.method, res.status_code, len(calls))
                assert "no-store" in res.headers["cache-control"]
                assert res.headers["referrer-policy"] == "no-referrer"
                assert marker not in res.text
            return route.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        context.route("**/*", respond)
        page = context.new_page()
        page.goto(ORIGIN + PATH + "#" + marker)
        form = page.locator("#setup-form")
        status = page.locator("#setup-status")
        expect(page).to_have_url(ORIGIN + PATH)
        if kind == "blocked":
            expect(status).to_contain_text("유효하지")
            expect(form).to_be_hidden()
            assert calls == ["verify"]
        else:
            expect(form).to_be_visible()
            if kind == "complete" and os.getenv("SETUP_REVIEW_SCREEN"):
                assert not page.locator("input[type=password]").first.input_value()
                page.screenshot(path=os.environ["SETUP_REVIEW_SCREEN"])
            first, second = page.locator("#setup-password"), page.locator("#setup-confirmation")
            value = secrets.token_urlsafe(25)
            first.fill(value)
            second.fill(secrets.token_urlsafe(25))
            form.locator("button").click()
            expect(status).to_contain_text("일치하지")
            assert calls == ["verify"]
            if kind == "changed":
                source.current = replace(source.current, observed=replace(source.binding, hr_version=uuid4()))
            second.fill(value)
            form.locator("button").click()
            if kind == "changed":
                expect(status).to_contain_text("유효하지")
                assert source.current.unused and not first.input_value() and not second.input_value()
            else:
                expect(page).to_have_url(ORIGIN + "/login?setup=complete")
                assert not source.current.unused
            assert calls == ["verify", "complete"]
        assert not unexpected and not context.cookies()
        page.close()
        http.portal.call(app.state.api.aclose)
    context.close()
    print("PASS", kind, "no session, no external requests")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            for kind in ("blocked", "changed", "complete"):
                exercise(browser, kind)
            browser.close()
    except Exception as e:
        import traceback
        print(type(e).__name__, [f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == __file__])
        raise SystemExit(1) from None
