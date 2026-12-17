"""Exercise the web authentication interface without a live database."""
from uuid import UUID

import pytest

from asgi_client import request
from rag_api.main import create_app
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
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("AUTH_PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv("AUTH_DATABASE_URL", "postgresql://rag_auth@localhost/auth")
    monkeypatch.setenv("AUTH_HMAC_KEY", "x" * 32)
    app = create_app()
    app.state.active_pack = "fixture"
    app.state.departments = {"IT": "IT"}
    app.state.login_service = AuthFixture()
    return app


def test_login_session_and_logout(app):
    path = "/api/v1/auth/"
    assert request(app, "GET", "/login").status_code == 404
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
    assert request(app, "GET", "/api/v1/ui/context").json()["authenticated"] is False
    assert request(app, "POST", "/api/v1/qa/answers", json={"question": "규정"}).status_code == 401
    assert request(app, "POST", "/api/v1/auth/login", json=PAYLOAD).status_code == 403
    complete_address = {**PAYLOAD, "identifier": "employee01@company.example"}
    assert request(app, "POST", "/api/v1/auth/login",
                   json=complete_address, headers={"Origin": ORIGIN}).status_code == 400
    result = request(app, "POST", "/api/v1/auth/login",
                     json={**PAYLOAD, "identifier": "limited01"}, headers={"Origin": ORIGIN})
    assert result.status_code == 429
    assert result.json()["error"]["retry_after"] == 19


def test_authenticated_cookie_passes_through_auth_resolver_and_fails_closed(app, monkeypatch):
    login = request(app, "POST", "/api/v1/auth/login", json=PAYLOAD, headers={"Origin": ORIGIN})
    assert login.status_code == 200
    headers = {"Cookie": f"{COOKIE}={TOKEN}"}

    ui = request(app, "GET", "/api/v1/ui/context", headers=headers)
    assert ui.status_code == 200
    assert ui.json()["authenticated"] is True

    async def broken_session(token):
        raise RuntimeError("synthetic session store failure")

    monkeypatch.setattr(app.state.login_service, "session", broken_session)
    failed = request(app, "GET", "/api/v1/ui/context", headers=headers)
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert "synthetic" not in failed.text


def test_application_status_does_not_issue_session(app):
    result = request(app, "POST", "/api/v1/auth/applications/status", json=PAYLOAD, headers={"Origin": ORIGIN})
    assert result.status_code == 200
    assert result.json() == {"status": "revision_requested", "can_edit": True}
    assert "Set-Cookie" not in result.headers


@pytest.mark.parametrize("missing", ["AUTH_PUBLIC_ORIGIN", "AUTH_HMAC_KEY", "AUTH_DATABASE_URL"])
def test_local_mode_requires_complete_configuration(monkeypatch, missing):
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("AUTH_PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv("AUTH_DATABASE_URL", "postgresql://rag_auth@localhost/auth")
    monkeypatch.setenv("AUTH_HMAC_KEY", "x" * 32)
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError, match=missing):
        create_app()


def test_partial_auth_configuration_cannot_leave_auth_disabled(monkeypatch):
    monkeypatch.delenv("AUTH_MODE", raising=False)
    monkeypatch.setenv("AUTH_PUBLIC_ORIGIN", ORIGIN)
    with pytest.raises(RuntimeError, match="AUTH_MODE"):
        create_app()


@pytest.mark.parametrize("mode", ["disabled", "ad", None])
def test_required_local_auth_rejects_other_modes(monkeypatch, mode):
    monkeypatch.setenv("AUTH_REQUIRED", "true")
    if mode is None:
        monkeypatch.delenv("AUTH_MODE", raising=False)
    else:
        monkeypatch.setenv("AUTH_MODE", mode)
    with pytest.raises(RuntimeError, match="AUTH_REQUIRED=true requires AUTH_MODE=local"):
        create_app()


def test_account_writes_use_existing_role_and_csrf_policy(app, monkeypatch):
    from unittest.mock import AsyncMock
    from rag_api.auth import account_operations

    monkeypatch.setenv("AUTH_ACCOUNT_DATABASE_URL", "postgresql://rag_account_ops@localhost/auth")
    monkeypatch.setenv("AUTH_ACCOUNT_WRITES_ENABLED", "true")
    monkeypatch.setenv("AUTH_SETUP_PASSWORD_MIN_LENGTH", "12")
    ops_client = create_app()
    assert ops_client.state.account_database_url != ops_client.state.login_database_url

    class Session:
        async def session(self, token):
            if token in ("dept_manager", "admin", "employee"):
                return {"user_id": UUID(int=1), "role": token}
            return None

    ops_client.state.login_service = Session()
    execute = AsyncMock(side_effect=[
        {"login_id": "fixture01", "status": "pending"},
        {"login_id": "fixture01", "status": "active"},
    ])
    monkeypatch.setattr(account_operations, "execute", execute)
    path = "/api/v1/auth/applications"
    commands = [
        (path, {"identifier": "fixture01", "name": "Fixture"}, "dept_manager", "admin"),
        (path + "/" + str(UUID(int=2)) + "/approve", {"dept_code": "IT", "role": "employee"}, "admin", "dept_manager"),
    ]
    for (url, payload, allowed, denied), expected in zip(commands, (201, 200), strict=True):
        assert request(ops_client, "POST", url, json=payload, headers={"Origin": ORIGIN}).status_code == 401
        rejected = request(ops_client, "POST", url, json=payload, headers={"Origin": ORIGIN, "Cookie": f"{COOKIE}={denied}"})
        assert rejected.status_code == 403
        cookie = {"Cookie": f"{COOKIE}={allowed}"}
        rejected = request(ops_client, "POST", url, json=payload, headers={"Origin": "https://other.test", **cookie})
        assert rejected.status_code == 403
        result = request(ops_client, "POST", url, json=payload, headers={"Origin": ORIGIN, **cookie})
        assert result.status_code == expected
        assert "initial_password" not in result.json()
        assert result.headers["Cache-Control"] == "no-store"
        assert "Set-Cookie" not in result.headers
    assert execute.await_count == 2
    ops_client.state.account_writes_enabled = False
    blocked = request(ops_client, "POST", path, json={"identifier": "fixture01", "name": "Fixture"},
                      headers={"Origin": ORIGIN, "Cookie": f"{COOKIE}=dept_manager"})
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "ACCOUNT_POLICY_PENDING"
    assert execute.await_count == 2


@pytest.mark.parametrize(("account_database", "writable"), [(False, False), (True, False), (True, True)])
def test_session_reports_account_management_settings(app, monkeypatch, account_database, writable):
    monkeypatch.delenv("AUTH_ACCOUNT_DATABASE_URL", raising=False)
    monkeypatch.setenv("AUTH_ACCOUNT_WRITES_ENABLED", str(writable).lower())
    monkeypatch.setenv("AUTH_SETUP_PASSWORD_MIN_LENGTH", "12")
    if account_database:
        monkeypatch.setenv("AUTH_ACCOUNT_DATABASE_URL", "postgresql://rag_account_ops@localhost/auth")
    configured = create_app()
    configured.state.login_service = app.state.login_service
    configured.state.login_service.token = TOKEN
    response = request(configured, "GET", "/api/v1/auth/me", headers={"Cookie": f"{COOKIE}={TOKEN}"})
    assert response.status_code == 200
    assert response.json()["account_management_available"] is account_database
    assert response.json()["account_writes_enabled"] is writable
    if not account_database:
        assert request(configured, "GET", "/api/v1/auth/applications").status_code == 404


def test_account_writes_require_dedicated_database(monkeypatch, app):
    monkeypatch.delenv("AUTH_ACCOUNT_DATABASE_URL", raising=False)
    monkeypatch.setenv("AUTH_ACCOUNT_WRITES_ENABLED", "true")
    with pytest.raises(RuntimeError, match="requires LOCAL and AUTH_ACCOUNT_DATABASE_URL"):
        create_app()


def test_account_operations_cannot_use_login_role(app, monkeypatch):
    monkeypatch.setenv("AUTH_ACCOUNT_DATABASE_URL", "postgresql://rag_auth@localhost/auth")
    with pytest.raises(RuntimeError, match="dedicated login"):
        create_app()


def test_account_writes_require_approved_password_length(app, monkeypatch):
    monkeypatch.setenv("AUTH_ACCOUNT_DATABASE_URL", "postgresql://rag_account_ops@localhost/auth")
    monkeypatch.setenv("AUTH_ACCOUNT_WRITES_ENABLED", "true")
    monkeypatch.delenv("AUTH_SETUP_PASSWORD_MIN_LENGTH", raising=False)
    with pytest.raises(RuntimeError, match="AUTH_SETUP_PASSWORD_MIN_LENGTH"):
        create_app()


def test_setup_error_and_bcrypt_boundaries(app, monkeypatch):
    from unittest.mock import AsyncMock
    import bcrypt
    from rag_api.auth import account_operations

    monkeypatch.setenv("AUTH_ACCOUNT_DATABASE_URL", "postgresql://rag_account_ops@localhost/auth")
    monkeypatch.setenv("AUTH_ACCOUNT_WRITES_ENABLED", "true")
    monkeypatch.setenv("AUTH_SETUP_PASSWORD_MIN_LENGTH", "12")
    ops = create_app()
    monkeypatch.setattr(account_operations, "limit_setup_requests", AsyncMock())
    token_result = AsyncMock(return_value={"status": "valid", "login_id": "setup-fixture"})
    monkeypatch.setattr(account_operations, "token_result", token_result)
    token = "T" * 43
    path = "/api/v1/auth/applications/password-setup"
    headers = {"Origin": ORIGIN}

    checked = request(ops, "POST", path + "/verify", json={"token": token}, headers=headers)
    assert checked.json()["min_length"] == 12
    for password, confirmation, error in [
        ("one password!", "different password!", "PASSWORD_MISMATCH"),
        (token, token, "PASSWORD_POLICY"),
        ("short", "short", "PASSWORD_POLICY"),
        ("한" * 25, "한" * 25, "PASSWORD_POLICY"),
    ]:
        result = request(ops, "POST", path + "/complete", headers=headers,
                         json={"token": token, "password": password, "confirmation": confirmation})
        assert result.json()["error"]["code"] == error
        assert password not in result.text

    password = "가나다 & abc!def"
    token_result.side_effect = [{"status": "valid"}, {"status": "completed"}]
    result = request(ops, "POST", path + "/complete", headers=headers,
                     json={"token": token, "password": password, "confirmation": password})
    assert result.json() == {"status": "completed"}
    verifier = token_result.await_args.args[-1]
    assert verifier.startswith("$2a$12$") and bcrypt.checkpw(password.encode(), verifier.encode())


def test_hr_primary_department_gates_approval(app, monkeypatch):
    from unittest.mock import AsyncMock

    from rag_api.auth import account_operations

    monkeypatch.setenv("AUTH_ACCOUNT_DATABASE_URL", "postgresql://rag_account_ops@localhost/auth")
    monkeypatch.setenv("AUTH_ACCOUNT_WRITES_ENABLED", "true")
    monkeypatch.setenv("AUTH_SETUP_PASSWORD_MIN_LENGTH", "12")
    configured = create_app()

    class Session:
        async def session(self, token):
            return {"user_id": UUID(int=1), "role": "dept_manager",
                    "dept_code": "HR" if token == "primary" else "IT", "extra_depts": ["HR"]}

    configured.state.login_service = Session()
    sql = AsyncMock(side_effect=[[], {"status": "password_setup_pending"}, {"status": "role_required"}, {"status": "rejected"}])
    monkeypatch.setattr(account_operations, "execute", sql)
    path = "/api/v1/auth/applications"
    approval = f"{path}/{UUID(int=2)}/approve"
    form = {"dept_code": "HR", "role": "new_hire"}
    for token, allowed in (("secondary", False), ("primary", True)):
        headers = {"Origin": ORIGIN, "Cookie": f"{COOKIE}={token}"}
        assert request(configured, "GET", "/api/v1/auth/me", headers=headers).json()["can_approve_applications"] is allowed
        assert request(configured, "GET", path, headers=headers).status_code == (200 if allowed else 403)
        assert request(configured, "POST", approval, headers=headers, json=form).status_code == (200 if allowed else 403)
    headers = {"Origin": ORIGIN, "Cookie": f"{COOKIE}=primary"}
    forbidden = request(configured, "POST", approval, headers=headers, json={**form, "role": "admin"})
    assert forbidden.status_code == 403 and forbidden.json()["error"]["code"] == "ROLE_REQUIRED"
    reviewed = request(configured, "POST", f"{path}/{UUID(int=2)}/review", headers=headers,
                       json={"decision": "reject", "reason": "소속 확인"})
    assert reviewed.status_code == 200 and reviewed.json()["status"] == "rejected"
    assert sql.await_count == 4
