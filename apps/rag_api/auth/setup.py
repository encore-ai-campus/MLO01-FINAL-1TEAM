"""Entry points for attaching web authentication to the backend application."""
import os
from contextlib import AsyncExitStack, asynccontextmanager
from ipaddress import ip_address
from urllib.parse import urlsplit

import asyncpg
from fastapi import FastAPI

from rag_api.auth import account_operations, routes
from rag_api.auth.login import LoginService
from rag_shared.auth_context import get_auth_context


def install(app: FastAPI) -> None:
    trusted = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
    try:
        if any(ip_address(peer).is_unspecified for peer in trusted.split(",")):
            raise ValueError
    except ValueError:
        raise RuntimeError("FORWARDED_ALLOW_IPS must contain only explicit proxy IP addresses") from None

    mode = os.environ.get("AUTH_MODE")
    required = os.environ.get("AUTH_REQUIRED", "false")
    if required not in ("true", "false"):
        raise RuntimeError("AUTH_REQUIRED must be true or false")
    if required == "true" and mode != "local":
        raise RuntimeError("AUTH_REQUIRED=true requires AUTH_MODE=local")
    account_url = os.environ.get("AUTH_ACCOUNT_DATABASE_URL")
    account_writes = os.environ.get("AUTH_ACCOUNT_WRITES_ENABLED", "false")
    if account_writes not in ("true", "false"):
        raise RuntimeError("AUTH_ACCOUNT_WRITES_ENABLED must be true or false")
    if account_writes == "true" and (mode != "local" or not account_url):
        raise RuntimeError("AUTH_ACCOUNT_WRITES_ENABLED requires LOCAL and AUTH_ACCOUNT_DATABASE_URL")
    setup_min_length = 0
    if account_writes == "true":
        try:
            setup_min_length = int(os.environ["AUTH_SETUP_PASSWORD_MIN_LENGTH"])
            if not 1 <= setup_min_length <= 72:
                raise ValueError
        except (KeyError, ValueError):
            raise RuntimeError("Set the approved AUTH_SETUP_PASSWORD_MIN_LENGTH (1–72)") from None

    settings = ("AUTH_PUBLIC_ORIGIN", "AUTH_HMAC_KEY", "AUTH_DATABASE_URL", "AUTH_ACCOUNT_DATABASE_URL")
    if mode in (None, "disabled"):
        if any(os.environ.get(name) for name in settings):
            raise RuntimeError("Set AUTH_MODE=local to configure LOCAL authentication")
        return
    if mode != "local":
        raise RuntimeError("AUTH_MODE must be disabled or local")

    origin_value = os.environ.get("AUTH_PUBLIC_ORIGIN", "").rstrip("/")
    secret = os.environ.get("AUTH_HMAC_KEY", "").encode()
    database_url = os.environ.get("AUTH_DATABASE_URL", "")
    try:
        origin = urlsplit(origin_value)
        port = origin.port
        dsn = urlsplit(database_url)
    except ValueError:
        raise RuntimeError("Invalid AUTH_PUBLIC_ORIGIN or AUTH_DATABASE_URL") from None
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path or "?" in origin_value or "#" in origin_value or port == 0
            or any(ch.isspace() for ch in origin_value) or len(secret.strip()) < 32
            or dsn.scheme not in ("postgres", "postgresql") or dsn.username != "rag_auth"
            or not dsn.hostname or not dsn.path.strip("/")):
        raise RuntimeError("Invalid AUTH_PUBLIC_ORIGIN, AUTH_HMAC_KEY or AUTH_DATABASE_URL")

    app.state.login_origin = origin_value
    app.state.login_hmac_key = secret
    app.state.login_database_url = database_url
    app.dependency_overrides[get_auth_context] = routes.authenticated_context
    app.include_router(routes.router)
    if account_url:
        try:
            accounts = urlsplit(account_url)
        except ValueError:
            raise RuntimeError("Invalid AUTH_ACCOUNT_DATABASE_URL") from None
        if (accounts.scheme not in ("postgres", "postgresql") or accounts.username != "rag_account_ops"
                or (accounts.hostname, accounts.port, accounts.path) != (dsn.hostname, dsn.port, dsn.path)):
            raise RuntimeError("AUTH_ACCOUNT_DATABASE_URL must use the dedicated login on the LOCAL database")
        app.state.account_database_url = account_url
        app.state.account_writes_enabled = account_writes == "true"
        app.state.setup_password_min_length = setup_min_length
        app.include_router(account_operations.router)


@asynccontextmanager
async def lifespan(app: FastAPI):
    database_url = getattr(app.state, "login_database_url", None)
    if not database_url:
        yield
        return

    cfg = app.state.cfg
    async with AsyncExitStack() as stack:
        pool = await stack.enter_async_context(asyncpg.create_pool(
            database_url, min_size=1, max_size=cfg.db_pool_size, timeout=cfg.db_connect_timeout_s,
        ))
        app.state.login_service = LoginService(pool, app.state.login_hmac_key)
        account_url = getattr(app.state, "account_database_url", None)
        if account_url:
            account_pool = await stack.enter_async_context(asyncpg.create_pool(
                account_url, min_size=1, max_size=cfg.db_pool_size, timeout=cfg.db_connect_timeout_s,
            ))
            if app.state.account_writes_enabled and not await account_pool.fetchval("""
                SELECT to_regprocedure('upmutok_accounts.register(uuid,text,text,text)') IS NOT NULL
                   AND to_regprocedure('upmutok_accounts.register(uuid,text,text,text,text)') IS NULL
                   AND to_regprocedure('upmutok_accounts.setup_issue(uuid,uuid,bytea,boolean)') IS NOT NULL
                   AND to_regprocedure('upmutok_accounts.setup_list(uuid)') IS NOT NULL
                   AND to_regprocedure('upmutok_accounts.approve(uuid,uuid,text,text,text)') IS NOT NULL
                   AND to_regprocedure('upmutok_accounts.setup_token(bytea,text)') IS NOT NULL
                   AND to_regprocedure('upmutok_accounts.setup_limit(inet)') IS NOT NULL
                   AND to_regprocedure('upmutok_accounts.review_application(uuid,uuid,text,text,text)') IS NOT NULL
            """):
                raise RuntimeError("Apply the reviewed LOCAL account operations DB migrations before enabling account writes")
            app.state.account_pool = account_pool
        yield
