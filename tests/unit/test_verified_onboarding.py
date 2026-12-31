"""Security boundaries for opt-in identity receipt and AD-only composition."""
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import asyncio
from fastapi import FastAPI
import httpx
import pytest

from rag_api.auth import routes, setup
from rag_api.auth.directory_login import DirectoryLogin, DirectoryPilot
from rag_api.auth.enrollment_routes import consumer
from rag_api.knowledge_engine.acl import access_filter, predicate, visible_predicate
from rag_api.qa.service import _check_sources
from rag_shared.auth_context import resolve_auth_context
from rag_shared.errors import ApiError
from rag_shared.policy.protection import Gate
from starlette.requests import Request


def test_recheck_at_model_boundary_and_provider_parity():
    async def run():
        version = uuid4()
        user = dict(user_id=uuid4(), role="new_hire", dept_code="FIN", extra_depts=[])
        service = NS(session=AsyncMock(return_value=user))
        state = NS(active_pack="base", login_service=service,
                   direct_hires=True, document_grants=AsyncMock(return_value=(version,)))
        request = Request(dict(type="http", method="GET", path="/api/v1/auth/me",
                               app=NS(state=state), headers=[(b"cookie", (routes.COOKIE+"="+uuid4().hex).encode())]))
        evidence = [NS(doc=NS(security_level="B", version_id=version))]
        previous = None
        for provider in ("local", "ad"):
            state.auth_mode = provider
            ctx = await resolve_auth_context(request, routes.authenticated_context)
            scope = access_filter(ctx, ["base"], datetime.now(UTC).date(), gate=Gate.READ)
            sql = predicate(scope)
            if previous:
                assert sql == previous
            previous = sql
            for fragment in (sql, visible_predicate(ctx, ["base"], gate=Gate.READ)):
                assert "current_version_id" in fragment.text and [version] in fragment.args
                assert ["PUBLIC", "ALL_EMP"] in fragment.args
            await _check_sources(ctx, evidence)
            assert service.session.await_args.kwargs == {"observe": True}
            with pytest.raises(ApiError) as denied:
                await _check_sources(ctx, [NS(doc=NS(security_level="A", version_id=uuid4()))])
            assert denied.value.http_status == 403
        original = ctx.model_dump()
        assert "_recheck" not in original
        state.document_grants.return_value = ()
        with pytest.raises(ApiError) as withdrawn:
            await _check_sources(ctx, evidence)
        assert withdrawn.value.http_status == 403
        service.session.return_value = None
        with pytest.raises(ApiError) as expired:
            await _check_sources(ctx, evidence)
        assert expired.value.http_status == 401
    asyncio.run(run())


def test_no_ad_fallback_or_local_account_writes(monkeypatch):
    p = DirectoryPilot(NS(login="synthetic"), None, None, uuid4(), 1, 1, "employee")
    monkeypatch.setenv("AUTH_REQUIRED", "true")
    monkeypatch.setenv("AUTH_MODE", "local")
    with pytest.raises(RuntimeError):
        setup.install(FastAPI(), directory=p)
    monkeypatch.setenv("AUTH_MODE", "ad")
    with pytest.raises(RuntimeError):
        setup.install(FastAPI())
    monkeypatch.setenv("AUTH_ACCOUNT_WRITES_ENABLED", "true")
    with pytest.raises(RuntimeError):
        setup.install(FastAPI(), directory=p)

    async def run():
        login = DirectoryLogin(None, uuid4().bytes, directory=p)
        with patch.object(login, "count_ip", new=AsyncMock()):
            for operation, code in [(login.verify("different", "", None), 401),
                                    (login.reauthenticate(None), 403),
                                    (login.verify("synthetic", "", None, application=True), 403)]:
                with pytest.raises(ApiError) as rejected:
                    await operation
                assert rejected.value.http_status == code
    asyncio.run(run())


def test_local_exchange_requires_opt_in_and_identity_proof():
    async def run():
        app = FastAPI()
        origin = "https://review.invalid"
        app.state.login_origin = origin
        app.state.login_service = object()
        app.state.direct_hires = NS(provider="local")
        app.include_router(consumer(object(), object()))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin,
                                     headers={"Origin": origin}) as client:
            path = "/api/v1/auth/applications/password-setup/receive"
            for mode, enabled in [("local", False), ("ad", True)]:
                app.state.auth_mode = mode
                app.state.setup_receive_enabled = enabled
                with pytest.raises(ApiError) as disabled:
                    await client.post(path, json={})
                assert disabled.value.http_status == 404
            app.state.auth_mode = "local"
            for bad in ({"login_id": "synthetic", "employee_no": "X"}, {}, {"identity_proof": "", "extra": ""}):
                response = await client.post(path, json=bad)
                assert response.status_code == 400 and "no-store" in response.headers["cache-control"]
                assert "token" not in response.json()
            with pytest.raises(ApiError) as denied:
                await client.post(path, json={}, headers={"Origin": "https://other.invalid"})
            assert denied.value.http_status == 403
    asyncio.run(run())


def test_no_local_enrollment_routes_on_ad_site():
    from rag_api.auth import managed_accounts, hires

    app = FastAPI()
    app.state.auth_mode = "ad"
    app.state.login_origin = "https://review.invalid"
    with pytest.raises(RuntimeError):
        managed_accounts.install(app, object(), object())
    with pytest.raises(RuntimeError):
        hires.install(app, object(), NS(hr_department="HR"), hires.Site("Example", lambda *_: (), frozenset()))


def test_receipt_web_projection_and_no_credential_forwarding():
    from ui.enrollment_entry import with_setup
    from ui import password_setup
    from ui.api_client import SESSION_COOKIE
    import secrets

    async def run():
        origin = "https://review.invalid"
        web = FastAPI()
        web.state.login_required = web.state.local_login_enabled = True
        web.state.setup_receive_enabled = True
        web.state.public_origin = origin
        web.state.api = object()
        app = with_setup(web, password_setup)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=origin, headers={"Origin": origin}) as client:
            path = "/password-setup/receive"
            payload = {"identity_proof": secrets.token_urlsafe(32)}
            with patch.object(password_setup, "call", new_callable=AsyncMock) as call:
                client.cookies.set(SESSION_COOKIE, uuid4().hex)
                assert (await client.post(path, json=payload)).status_code == 403
                client.cookies.clear()
                assert (await client.post(path+"?invalid=1", json=payload)).status_code == 404
                call.assert_not_awaited()
                call.return_value = {"status": "issued"}
                assert (await client.post(path, json=payload)).status_code == 503
                call.return_value = {"status": "issued", "token": secrets.token_urlsafe(32), "private": True}
                result = await client.post(path, json=payload)
                assert result.status_code == 200 and set(result.json()) == {"status", "token"}
                assert call.await_args.kwargs["anonymous"] is True
                assert result.headers["referrer-policy"] == "no-referrer"
                assert "no-store" in result.headers["cache-control"]
    asyncio.run(run())
