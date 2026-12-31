"""Exercise Compose and LOCAL account contracts without a daemon, database or users."""

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
import httpx

from rag_api.auth import account_operations, setup
from rag_shared.errors import install_error_handlers
from ui.main import create_app


ORIGIN = "https://officemanlab.com"
LOGIN = "postgresql://rag_auth@db.invalid/fixture"
ACCOUNTS = "postgresql://rag_account_ops@db.invalid/fixture"


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def render(path, service, values):
    with tempfile.TemporaryDirectory() as tmp:
        fixture = Path(tmp).resolve() / "synthetic.env"
        fixture.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
        env = {k: os.environ[k] for k in ("PATH", "HOME", "SYSTEMROOT", "USERPROFILE") if k in os.environ}
        env["RAG_SERVICE_ENV_FILE"] = fixture.as_posix()
        output = subprocess.check_output(
            ["docker", "compose", "--env-file", str(fixture), "-f", str(path),
             "config", "--format", "json"], env=env,
        )
        return json.loads(output)["services"][service]["environment"]


def web_contract(path, strict):
    for enabled in (False, True):
        values = dict(WEB_IMAGE="web:fixture", APP_API_ORIGIN="https://app.invalid",
                      WEB_PUBLIC_ORIGIN=ORIGIN)
        if enabled:
            values.update(WEB_LOCAL_LOGIN_ENABLED="true", WEB_LOGIN_REQUIRED="true",
                          WEB_APPLICATION_STATUS_ENABLED="true")
        web = render(path, "ui", values)
        for key in ("WEB_LOCAL_LOGIN_ENABLED", "WEB_APPLICATION_STATUS_ENABLED"):
            require(web.get(key) == str(enabled).lower(), f"Unexpected {key}")
        if "WEB_LOGIN_REQUIRED" in web or strict:
            require(web.get("WEB_LOGIN_REQUIRED") == str(enabled).lower(), "Missing login flag forwarding")
        elif enabled:
            print("::warning::WEB_LOGIN_REQUIRED not forwarded. Explicit flag rollout remains blocked.")
        require(not any(key.startswith("AUTH_") for key in web), "APP settings leaked into WEB")
        require(web.get("WEB_PUBLIC_ORIGIN") == ORIGIN, "Unexpected public origin")
        with patch.dict(os.environ, web, clear=True):
            state = create_app().state
            require(state.login_required and state.local_login_enabled is enabled
                    and state.application_status_enabled is enabled, "Unexpected official login policy")
            if enabled:
                try:
                    create_app(public_origin="http://localhost")
                except ValueError:
                    pass
                else:
                    raise SystemExit("LOCAL accepted plain HTTP")


def install(env):
    app = FastAPI()
    install_error_handlers(app, lambda _: "fixture")
    with patch.dict(os.environ, env, clear=True):
        setup.install(app)
    return app


async def account_contract():
    values = dict(RAG_IMAGE="app:fixture", AUTH_REQUIRED="true", AUTH_MODE="local",
                  AUTH_PUBLIC_ORIGIN=ORIGIN, AUTH_HMAC_KEY=secrets.token_hex(32),
                  AUTH_DATABASE_URL=LOGIN, AUTH_ACCOUNT_DATABASE_URL=ACCOUNTS)
    for overrides in ({"AUTH_MODE": "disabled"}, {"AUTH_MODE": "ad"},
                      {"AUTH_ACCOUNT_DATABASE_URL": LOGIN},
                      {"AUTH_ACCOUNT_DATABASE_URL": ACCOUNTS + "_other"},
                      {"AUTH_ACCOUNT_DATABASE_URL": ACCOUNTS.replace("db.invalid", "other.invalid")},
                      {"AUTH_ACCOUNT_DATABASE_URL": "", "AUTH_ACCOUNT_WRITES_ENABLED": "true"},
                      {"AUTH_ACCOUNT_WRITES_ENABLED": "yes"}):
        try:
            install({**values, **overrides})
        except RuntimeError:
            continue
        raise SystemExit("Invalid LOCAL or account DB configuration was accepted")

    login_only = install({k: v for k, v in values.items() if k != "AUTH_ACCOUNT_DATABASE_URL"})
    require(not hasattr(login_only.state, "account_database_url"), "Unexpected account pool")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=login_only), base_url=ORIGIN) as client:
        require((await client.get("/api/v1/auth/applications")).status_code == 404,
                "Account routes exposed without account DB configuration")
    for enabled in (False, True):
        if enabled:
            values["AUTH_ACCOUNT_WRITES_ENABLED"] = "true"
        env = render("infra/app/compose.yml", "rag-api", values)
        require(all(env.get(k) == v for k, v in values.items() if k.startswith("AUTH_")),
                "APP lost a synthetic LOCAL setting")
        app = install(env)
        require(app.state.account_writes_enabled is enabled and app.state.login_database_url == LOGIN
                and app.state.account_database_url == ACCOUNTS, "Unexpected account policy")
        # No lifespan or DB connection. Exercise the actual router and substitute only actor and DB.
        fetch = AsyncMock(return_value="{}")
        app.state.account_pool = AsyncMock(fetchval=fetch)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            for suffix, role, payload, status in (
                ("", "dept_manager", dict(identifier="sample", name="Fixture"), 201),
                ("/00000000-0000-4000-8000-000000000001/approve", "admin",
                 dict(role="new_hire", dept_code="FIXTURE"), 200),
            ):
                for actor, origin, expected in (
                    ("employee", ORIGIN, 403), (role, "https://other.invalid", 403),
                    (role, ORIGIN, status if enabled else 409),
                ):
                    fetch.reset_mock()
                    with patch.object(account_operations, "current_account",
                                      AsyncMock(return_value=dict(role=actor, user_id="fixture"))):
                        response = await client.post("/api/v1/auth/applications" + suffix,
                                                     headers={"Origin": origin}, json=payload)
                    require(response.status_code == expected and fetch.await_count == int(expected < 300),
                            f"Account write boundary failed: {role}, {actor}, expected {expected}, "
                            f"received {response.status_code}")


if __name__ == "__main__":
    web_contract("infra/web/compose.yml", "--require-forwarding" in sys.argv)
    asyncio.run(account_contract())
    print("Official session policy, LOCAL settings, separate DB roles and account write gates passed")
