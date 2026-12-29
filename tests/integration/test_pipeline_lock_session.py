"""연결 유지 설정이 실제 계정의 연결에 듣는지(서버가 연결의 소켓에서 읽어 주는 값). 전원을 끊는 시험은 아님."""
import asyncio

import asyncpg
import pytest
from test_api_rate_limits import isolated_db

from rag_pipeline.reservation_locks import LOCK_SESSION


@pytest.mark.parametrize("role", ["rag_pipeline", "rag_batch"])
def test_a_dead_peer_is_noticed_in_about_a_minute(role):
    async def go():
        async with isolated_db() as db:
            conn = await asyncpg.connect(db.dsn(role), server_settings=LOCK_SESSION)
            try:
                rows = await conn.fetch("SELECT name, setting::int AS value FROM pg_settings WHERE name LIKE 'tcp_keepalives%'")
                assert await conn.fetchval("SELECT client_addr IS NOT NULL FROM pg_stat_activity WHERE pid = pg_backend_pid()")  # TCP 연결
            finally:
                await conn.close()
            kept = {r["name"].removeprefix("tcp_keepalives_"): r["value"] for r in rows}
            assert kept["idle"] + kept["interval"] * kept["count"] == 60
    asyncio.run(go())
