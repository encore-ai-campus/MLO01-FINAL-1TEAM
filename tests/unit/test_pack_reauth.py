"""Exercise the actual admin dependency and LOCAL resolver without mutating settings."""
from unittest.mock import AsyncMock, patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rag_api.adapters.rest import admin_settings as admin
from rag_api.auth.login import COOKIE
from rag_api.auth.pack_reauth import PackGrants
from rag_api.auth.routes import authenticated_context
from rag_shared.auth_context import install_auth_resolver
from rag_shared.errors import ApiError, install_error_handlers

ORIGIN = "https://web.test"
BASE = "/admin/v1/packs/"
CHANGE = {"active_pack": "retail"}
RESULT = dict(active_pack="retail", available_packs=["retail"], status="synced",
              sync_details={"app": "synced", "pipe": "synced"}, trace_id="test")


class Sessions:
    async def session(self, token):
        if token not in ("admin", "other", "employee", "dept_manager"):
            return None
        return dict(user_id=UUID(int=1), dept_code="HR", extra_depts=[],
                    role="admin" if token == "other" else token)

    async def reauthenticate(self, user, session, password, address):
        if password != "fixture":
            raise ApiError(401, "INVALID_CREDENTIALS", "denied")


def test_single_use_pack_reauth():
    app = FastAPI()
    app.state.active_pack = "it_service"
    app.state.login_service = Sessions()
    app.state.login_origin = ORIGIN
    app.state.pack_grants = PackGrants()
    app.state.pool = app.state.cfg = object()
    install_auth_resolver(app, authenticated_context)
    app.include_router(admin.router, prefix="/admin/v1")
    install_error_handlers(app, lambda _: "test")
    with TestClient(app, base_url=ORIGIN) as client, patch.object(admin, "pii_block", return_value=()), \
            patch.object(admin.packs, "switch_active_pack", AsyncMock(return_value=RESULT)) as switch:
        client.headers.update({"Origin": ORIGIN, "Cookie": f"{COOKIE}=admin"})

        def issue(password="fixture"):
            return client.post(BASE + "reauth", json={"password": password, "change": CHANGE})

        def use(ticket="", body=CHANGE):
            return client.put(BASE + "active", json=body, headers={"X-Pack-Reauth": ticket})

        assert use().status_code == 403
        for role in ("employee", "dept_manager", "expired"):
            client.headers["Cookie"] = f"{COOKIE}={role}"
            assert issue().status_code == (401 if role == "expired" else 403)
            assert use().status_code == (401 if role == "expired" else 403)
        client.headers["Cookie"] = f"{COOKIE}=admin"
        assert issue("wrong").status_code == 401
        client.headers["Origin"] = "https://other.test"
        assert issue().status_code == 403
        client.headers["Origin"] = ORIGIN
        for raw in (b"{", b"[]", b"[" * 3000 + b"]" * 3000, b'{"password":42,"change":{}}'):
            bad = client.post(BASE + "reauth", content=raw, headers={"Content-Type": "application/json"})
            assert bad.status_code == 403 and bad.json()["error"]["code"] == "REAUTH_REQUIRED"
        ticket = issue().json()["grant"]
        client.headers["Cookie"] = f"{COOKIE}=other"
        assert use(ticket).status_code == 403
        client.headers["Cookie"] = f"{COOKIE}=admin"
        assert use(issue().json()["grant"], {"active_pack": "other"}).status_code == 403
        with patch("rag_api.auth.pack_reauth.monotonic", side_effect=[0, 30]):
            assert use(issue().json()["grant"]).status_code == 403
        switch.assert_not_awaited()
        ticket = issue().json()["grant"]
        assert use(ticket).status_code == 200
        assert use(ticket).status_code == 403
        switch.assert_awaited_once()


def test_grant_is_bound_to_user_and_session_even_if_change_is_identical():
    import pytest
    from rag_shared.errors import ApiError
    grants = PackGrants()
    for uid, cookie in ((UUID(int=2), "one"), (UUID(int=1), "two")):
        ticket = grants.issue(UUID(int=1), "one", CHANGE)
        with pytest.raises(ApiError):
            grants.consume(ticket, uid, cookie, CHANGE)
        with pytest.raises(ApiError):
            grants.consume(ticket, UUID(int=1), "one", CHANGE)


def test_disabled_auth_never_issues_a_grant(monkeypatch):
    from rag_api.auth.setup import install
    for key in ("AUTH_DATABASE_URL", "AUTH_HMAC_KEY", "AUTH_PUBLIC_ORIGIN", "AUTH_ACCOUNT_DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    monkeypatch.setenv("AUTH_ACCOUNT_WRITES_ENABLED", "false")
    app = FastAPI()
    install(app)
    assert not hasattr(app.state, "pack_grants")
    assert not hasattr(app.state, "login_service")
