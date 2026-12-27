"""Session ownership shared by the upload and its recovery."""
from contextlib import asynccontextmanager, suppress

import asyncpg

JOB_LOCK = 2  # Same namespace as the processing worker.
RECONCILE_LOCK = 1
# 세션 잠금을 쥐는 연결은 모두 이 설정으로 붙음. 서버 전원이나 망이 끊기면 PG 가 기본값으로는 두 시간 뒤에야 알아채 잠금이 그대로 남으므로,
# 30초 동안 말이 없으면 10초마다 세 번 물어보고(1분쯤) 연결을 끝내게 함
LOCK_SESSION = {"timezone": "Asia/Seoul", "tcp_keepalives_idle": "30", "tcp_keepalives_interval": "10", "tcp_keepalives_count": "3"}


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
        if held:
            await _release(conn, namespace, key)


async def _release(conn, namespace: int, key: str) -> None:
    """끊긴 연결에는 풀기를 보내지 않고, 풀기 실패는 삼킴."""
    if connection_lost(conn):
        return
    with suppress(asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError):
        await unlock_advisory(conn, namespace, key)


@asynccontextmanager
async def shared_lock(conn, namespace: int, key: str):
    """여럿이 함께 쥐는 잠금. 혼자 쥔 쪽이 있으면 기다리지 않고 거짓."""
    held = await conn.fetchval("SELECT pg_try_advisory_lock_shared($1, hashtext($2))", namespace, key)
    try:
        yield held
    finally:
        if held and not connection_lost(conn):
            with suppress(asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError):
                await conn.execute("SELECT pg_advisory_unlock_shared($1, hashtext($2))", namespace, key)


async def lock_document_id(conn, doc_id: str) -> None:
    """업로드 예약(`PgIntake.reserve`)의 채번(6) · 문서 번호(5) 잠금을 같은 차례로. 이 트랜잭션이 넣는 번호를 업로드가 함께 가져가지 않게."""
    await conn.execute("SELECT pg_advisory_xact_lock(6, hashtext($1))", "".join(doc_id.rpartition("-")[:2]))
    await conn.execute("SELECT pg_advisory_xact_lock(5, hashtext($1))", doc_id)
