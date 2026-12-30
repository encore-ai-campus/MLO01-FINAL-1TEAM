"""Optional host integration. Never imported by the default service entry point."""
from contextlib import asynccontextmanager
import os
import re
from urllib.parse import urlsplit

from .managed_accounts import install


async def check_source(conn, controls, login_url):
    row = await conn.fetchrow("""
        SELECT current_database() AS db, current_setting('cluster_name') AS cluster,
               current_user AS account, current_setting('is_superuser') AS elevated,
               to_regclass('upmutok_accounts.application') IS NOT NULL AS installed
    """)
    if not row["installed"] or urlsplit(login_url).path != "/" + row["db"]:
        raise RuntimeError("Missing reviewed account schema")
    if controls.isolated is True:
        if (row["cluster"] != "local-init-disposable"
                or not re.fullmatch("local_init_lab_[0-9a-f]{32}", row["db"])
                or urlsplit(login_url).hostname != "127.0.0.1"):
            raise RuntimeError("Synthetic controls require a disposable DB")
    elif (controls.isolated is not False or row["elevated"] != "off"
          or row["account"] != "rag_account_ops"):
        raise RuntimeError("Dedicated account service required")
    if await controls.authorized(conn) is not True:
        raise RuntimeError("Independent authorization unavailable")


def create_reviewed_app(pool, controls):
    """Host supplies a managed pool and trusted adapters, never a request or env switch."""
    if (pool is None or controls is None or os.getenv("AUTH_MODE") != "local"
            or os.getenv("AUTH_REQUIRED") != "true" or os.getenv("AUTH_ACCOUNT_DATABASE_URL")
            or os.getenv("AUTH_ACCOUNT_WRITES_ENABLED", "false") != "false"
            or not all(callable(getattr(controls, name, None)) for name in ("authorized", "attest", "deliver"))):
        raise RuntimeError("Approved LOCAL adapters required")
    from rag_api.main import create_app
    app = create_app()
    default = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with default(application):
            async with pool.acquire() as conn:
                await check_source(conn, controls, application.state.login_database_url)
            yield

    app.router.lifespan_context = lifespan
    install(app, pool, controls)
    return app
