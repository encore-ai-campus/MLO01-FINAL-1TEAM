"""Entry points for attaching web authentication to the backend application."""
import os
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from ipaddress import ip_address
from urllib.parse import urlsplit

import asyncpg
from fastapi import FastAPI

from rag_api.auth import account_operations, routes
from rag_api.auth.login import (
    DEFAULT_IP_LIMIT,
    DEFAULT_IP_WINDOW_S,
    DEFAULT_LOCK_MAX_FAILURES,
    DEFAULT_LOCK_WINDOW_S,
    DEFAULT_SESSION_IDLE_S,
    LoginService,
)
from rag_shared.auth_context import install_auth_resolver


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
        if value < 1:
            raise ValueError
    except ValueError:
        raise RuntimeError(f"{name} must be a positive integer") from None
    return value


def install(app: FastAPI, *, directory=None) -> None:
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
    if directory is not None:
        from .directory_login import DirectoryPilot
        if (type(directory) is not DirectoryPilot or mode != "ad" or required != "true"
                or os.environ.get("AUTH_ACCOUNT_DATABASE_URL")):
            raise RuntimeError("Directory pilot requires an isolated AD-only site")
    if required == "true" and mode != "local" and directory is None:
        raise RuntimeError("AUTH_REQUIRED=true requires AUTH_MODE=local")
    account_url = os.environ.get("AUTH_ACCOUNT_DATABASE_URL")
    account_writes = os.environ.get("AUTH_ACCOUNT_WRITES_ENABLED", "false")
    if account_writes not in ("true", "false"):
        raise RuntimeError("AUTH_ACCOUNT_WRITES_ENABLED must be true or false")
    if account_writes == "true" and (mode != "local" or not account_url):
        raise RuntimeError("AUTH_ACCOUNT_WRITES_ENABLED requires LOCAL and AUTH_ACCOUNT_DATABASE_URL")
    settings = ("AUTH_PUBLIC_ORIGIN", "AUTH_HMAC_KEY", "AUTH_DATABASE_URL", "AUTH_ACCOUNT_DATABASE_URL")
    if mode in (None, "disabled"):
        if any(os.environ.get(name) for name in settings):
            raise RuntimeError("Set AUTH_MODE=local to configure LOCAL authentication")
        return
    if mode != "local" and directory is None:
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

    from rag_api.auth.pack_reauth import PackGrants

    app.state.auth_mode = mode
    app.state.directory = directory
    app.state.pack_grants = PackGrants()
    app.state.login_origin = origin_value
    app.state.login_hmac_key = secret
    app.state.login_database_url = database_url
    # LOCAL DB failure counters and purge_expired_records() retention.
    attempts = _positive_int("AUTH_LOCK_MAX_FAILURES", DEFAULT_LOCK_MAX_FAILURES)
    window = _positive_int("AUTH_LOCK_WINDOW_S", DEFAULT_LOCK_WINDOW_S)
    if attempts > 5:
        raise RuntimeError("AUTH_LOCK_MAX_FAILURES must be at most 5")
    if window > 900:
        raise RuntimeError("AUTH_LOCK_WINDOW_S must be at most 900")
    app.state.login_lock_window = timedelta(seconds=window)
    app.state.login_lock_max_failures = attempts
    app.state.login_session_idle = timedelta(seconds=_positive_int("AUTH_SESSION_IDLE_S", DEFAULT_SESSION_IDLE_S))
    app.state.login_ip_window = timedelta(seconds=_positive_int("AUTH_IP_WINDOW_S", DEFAULT_IP_WINDOW_S))
    app.state.login_ip_limit = _positive_int("AUTH_IP_LIMIT", DEFAULT_IP_LIMIT)
    install_auth_resolver(app, routes.authenticated_context)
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
        service = LoginService
        options = {}
        directory = getattr(app.state, "directory", None)
        if directory is not None:
            from .directory_login import DirectoryLogin
            service = DirectoryLogin
            options["directory"] = directory
        app.state.login_service = service(
            pool,
            app.state.login_hmac_key,
            lock_window=getattr(app.state, "login_lock_window", None),
            lock_max_failures=getattr(app.state, "login_lock_max_failures", None),
            session_idle=getattr(app.state, "login_session_idle", None),
            ip_window=getattr(app.state, "login_ip_window", None),
            ip_limit=getattr(app.state, "login_ip_limit", None),
            **options,
        )
        account_url = getattr(app.state, "account_database_url", None)
        if account_url:
            app.state.account_pool = await stack.enter_async_context(asyncpg.create_pool(
                account_url, min_size=1, max_size=cfg.db_pool_size, timeout=cfg.db_connect_timeout_s,
            ))
        yield
