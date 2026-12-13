"""Session ownership shared by the upload and its recovery."""
from contextlib import asynccontextmanager, suppress

import asyncpg

JOB_LOCK = 2  # Same namespace as the processing worker.
RECONCILE_LOCK = 1


def connection_lost(conn) -> bool:
    try:
        return conn.is_closed()
    except asyncpg.InterfaceError:  # asyncpg may detach the pool proxy as soon as the session dies.
        return True


async def try_advisory_lock(conn, namespace: int, key: str) -> bool:
    return await conn.fetchval("SELECT pg_try_advisory_lock($1, hashtext($2))", namespace, key)


async def unlock_advisory(conn, namespace: int, key: str) -> None:
    await conn.execute("SELECT pg_advisory_unlock($1, hashtext($2))", namespace, key)


@asynccontextmanager
async def advisory_lock(conn, namespace: int, key: str, *, wait: bool = False):
    if wait:
        await conn.execute("SELECT pg_advisory_lock($1, hashtext($2))", namespace, key)
        held = True
    else:
        held = await try_advisory_lock(conn, namespace, key)
    try:
        yield held
    finally:
        if held and not connection_lost(conn):
            with suppress(asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError):
                await unlock_advisory(conn, namespace, key)
