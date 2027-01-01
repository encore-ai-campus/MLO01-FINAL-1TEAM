"""Exercise the web authentication interface without a live database."""
from datetime import date
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from asgi_client import request
from rag_api.main import create_app
from rag_api.auth.login import COOKIE, throttled
from rag_shared import account_state

pytestmark = pytest.mark.usefixtures("open_accounts")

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

    async def session(self, token, *, observe=False):
        self.observed = observe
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


def test_only_session_checks_support_observation(app):
    service = app.state.login_service
    service.token = TOKEN
    headers = {"Cookie": f"{COOKIE}={TOKEN}", "X-Upmutok-Session": "observe"}
    for path in ("/api/v1/auth/me", "/api/v1/ui/context"):
        service.observed = False
        assert request(app, "GET", path, headers=headers).status_code == 200
        assert service.observed is True
    assert request(app, "GET", "/api/v1/auth/me", headers={"Cookie": f"{COOKIE}={TOKEN}"}).status_code == 200
    assert service.observed is False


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


def test_an_expired_person_can_still_log_out(app, monkeypatch):
    request(app, "POST", "/api/v1/auth/login", json=PAYLOAD, headers={"Origin": ORIGIN})
    headers = {"Cookie": f"{COOKIE}={TOKEN}", "Origin": ORIGIN}
    monkeypatch.setattr(account_state, "read_account", AsyncMock(return_value={"approved": True, "expired": True, "access_end_date": date(2027, 1, 1), "granted_depts": []}))
    stopped = request(app, "GET", "/api/v1/ui/context", headers=headers)
    assert (stopped.status_code, stopped.json()["error"]["code"]) == (403, "ACCOUNT_EXPIRED")
    assert request(app, "POST", "/api/v1/auth/logout", headers=headers).status_code == 204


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
        assert ("initial_password" in result.json()) == (expected == 201)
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


def test_auth_timing_env_constants_and_validation(app, monkeypatch):
    from datetime import timedelta

    from rag_api.auth.login import (
        DEFAULT_IP_LIMIT,
        DEFAULT_IP_WINDOW_S,
        DEFAULT_LOCK_MAX_FAILURES,
        DEFAULT_LOCK_WINDOW_S,
        DEFAULT_SESSION_IDLE_S,
        IDLE,
        IP_LIMIT,
        IP_WINDOW,
        LOCK_MAX_FAILURES,
        LoginService,
        WINDOW,
    )

    assert (DEFAULT_LOCK_WINDOW_S, DEFAULT_LOCK_MAX_FAILURES, DEFAULT_SESSION_IDLE_S, DEFAULT_IP_WINDOW_S, DEFAULT_IP_LIMIT) == (
        900, 5, 3600, 60, 60
    )
    assert (WINDOW, LOCK_MAX_FAILURES, IDLE, IP_WINDOW, IP_LIMIT) == (
        timedelta(seconds=900), 5, timedelta(seconds=3600), timedelta(seconds=60), 60
    )
    default_svc = LoginService(None, b"k" * 32)
    assert (default_svc.lock_window, default_svc.lock_max_failures, default_svc.session_idle,
            default_svc.ip_window, default_svc.ip_limit) == (WINDOW, LOCK_MAX_FAILURES, IDLE, IP_WINDOW, IP_LIMIT)

    with monkeypatch.context() as env:
        env.delenv("AUTH_LOCK_MAX_FAILURES", raising=False)
        env.delenv("AUTH_LOCK_WINDOW_S", raising=False)
        defaults = create_app().state
        assert (defaults.login_lock_max_failures, defaults.login_lock_window) == (5, timedelta(seconds=900))

    for attempts, seconds in ((1, 1), (5, 900)):
        with monkeypatch.context() as env:
            env.setenv("AUTH_LOCK_MAX_FAILURES", str(attempts))
            env.setenv("AUTH_LOCK_WINDOW_S", str(seconds))
            state = create_app().state
            assert (state.login_lock_max_failures, state.login_lock_window) == (attempts, timedelta(seconds=seconds))

    monkeypatch.setenv("AUTH_LOCK_WINDOW_S", "300")
    monkeypatch.setenv("AUTH_LOCK_MAX_FAILURES", "3")
    monkeypatch.setenv("AUTH_SESSION_IDLE_S", "1800")
    monkeypatch.setenv("AUTH_IP_WINDOW_S", "30")
    monkeypatch.setenv("AUTH_IP_LIMIT", "25")
    configured = create_app()
    assert configured.state.login_lock_window == timedelta(seconds=300)
    assert configured.state.login_lock_max_failures == 3
    assert configured.state.login_session_idle == timedelta(seconds=1800)
    assert configured.state.login_ip_window == timedelta(seconds=30)
    assert configured.state.login_ip_limit == 25

    for env_name, invalid in (
        ("AUTH_LOCK_MAX_FAILURES", (0, 6)),
        ("AUTH_LOCK_WINDOW_S", (0, 901, 10**19)),
        ("AUTH_SESSION_IDLE_S", (0,)),
        ("AUTH_IP_WINDOW_S", (0,)),
        ("AUTH_IP_LIMIT", (0,)),
    ):
        for value in invalid:
            with monkeypatch.context() as env:
                env.setenv(env_name, str(value))
                with pytest.raises(RuntimeError, match=env_name):
                    create_app()
