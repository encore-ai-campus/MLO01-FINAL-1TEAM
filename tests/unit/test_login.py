"""Exercise the web authentication interface without a live database."""
from uuid import UUID

import pytest

from asgi_client import request
from rag_api.main import create_app
from rag_api.auth import setup
from rag_api.auth.login import COOKIE, throttled

ORIGIN = "https://work.example"
PAYLOAD = {"identifier": "employee01", "password": "a-password"}
TOKEN = "x" * 43


class AuthFixture:
    def __init__(self):
        self.token = None

    async def verify(self, identifier, password, address, *, application=False, trace_id=None):
        if identifier == "limited01":
            raise throttled(19)
        if application:
            return {"status": "revision_requested", "can_edit": True}
        self.token = TOKEN
        return TOKEN

    async def session(self, token):
        if self.token and self.token == token:
            return {"user_id": UUID(int=1), "name": "직원", "dept_code": "IT",
                    "role": "employee", "extra_depts": []}

    async def logout(self, token):
        if self.token == token:
            self.token = None


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("AUTH_PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv("AUTH_DATABASE_URL", "postgresql://test/auth")
    monkeypatch.setenv("AUTH_HMAC_KEY", "x" * 32)
    app = create_app()
    setup.install(app)
    app.state.login_service = AuthFixture()
    return app


def test_login_session_and_logout(app):
    path = "/api/v1/auth/"
    page = request(app, "GET", "/login")
    assert page.status_code == 200
    assert 'name="identifier" type="text"' in page.text
    assert 'type="email"' not in page.text
    assert "오피스 만렙들" in page.text
    assert 'class="company-domain"' not in page.text
    assert 'name="password" type="password" autocomplete="current-password"' in page.text
    assert 'class="password-toggle"' not in page.text
    assert request(app, "GET", path + "me").status_code == 401
    result = request(app, "POST", path + "login", json=PAYLOAD, headers={"Origin": ORIGIN})
    assert result.status_code == 200
    assert result.cookies.get(COOKIE) == TOKEN
    assert all(flag in result.headers["Set-Cookie"] for flag in ("Secure", "HttpOnly", "SameSite=lax"))
    headers = {"Cookie": f"{COOKIE}={TOKEN}", "Origin": ORIGIN}
    assert request(app, "GET", path + "me", headers=headers).json()["role"] == "employee"
    assert request(app, "POST", path + "logout", headers=headers).status_code == 204
    assert request(app, "GET", path + "me", headers=headers).status_code == 401


def test_protection_and_ip_limit_response(app):
    assert request(app, "POST", "/api/v1/search/documents", json={"query": "규정"}).status_code == 401
    assert request(app, "POST", "/api/v1/auth/login", json=PAYLOAD).status_code == 403
    complete_address = {**PAYLOAD, "identifier": "employee01@company.example"}
    assert request(app, "POST", "/api/v1/auth/login",
                   json=complete_address, headers={"Origin": ORIGIN}).status_code == 400
    result = request(app, "POST", "/api/v1/auth/login",
                     json={**PAYLOAD, "identifier": "limited01"}, headers={"Origin": ORIGIN})
    assert result.status_code == 429
    assert result.json()["error"]["retry_after"] == 19


def test_application_status_does_not_issue_session(app):
    result = request(app, "POST", "/api/v1/auth/applications/status", json=PAYLOAD, headers={"Origin": ORIGIN})
    assert result.status_code == 200
    assert result.json() == {"status": "revision_requested", "can_edit": True}
    assert "Set-Cookie" not in result.headers
