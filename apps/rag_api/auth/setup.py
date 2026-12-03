"""Entry points for attaching web authentication to the backend application."""
import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import asyncpg
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from rag_api.auth import routes
from rag_api.auth.login import LoginService
from rag_shared.auth_context import get_auth_context


def install(app: FastAPI) -> None:
    origin_value = os.environ.get("AUTH_PUBLIC_ORIGIN", "").rstrip("/")
    if not origin_value:
        return

    origin = urlsplit(origin_value)
    secret = os.environ.get("AUTH_HMAC_KEY", "").encode()
    database_url = os.environ.get("AUTH_DATABASE_URL")
    if (origin.scheme != "https" or not origin.hostname or origin.username or origin.password
            or origin.path or origin.query or origin.fragment or len(secret) < 32 or not database_url):
        raise RuntimeError("Invalid AUTH_PUBLIC_ORIGIN, AUTH_HMAC_KEY or AUTH_DATABASE_URL")

    app.state.login_origin = origin_value
    app.state.login_hmac_key = secret
    app.state.login_database_url = database_url
    app.dependency_overrides[get_auth_context] = routes.authenticated_context
    app.include_router(routes.router)
    app.mount("/login-assets", StaticFiles(directory=routes.ASSETS), name="login-assets")


@asynccontextmanager
async def lifespan(app: FastAPI):
    database_url = getattr(app.state, "login_database_url", None)
    if not database_url:
        yield
        return

    cfg = app.state.cfg
    async with asyncpg.create_pool(
        database_url, min_size=1, max_size=cfg.db_pool_size, timeout=cfg.db_connect_timeout_s,
    ) as pool:
        app.state.login_service = LoginService(pool, app.state.login_hmac_key)
        yield
