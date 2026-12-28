"""상태 주소가 실제 DB 를 봄: 내려가면 503, 올라오면 200, 자리가 다 차면 200. 시험마다 제 데이터베이스와 제 계정이라 다른 시험에 닿지 않음."""
import asyncio
import os
import uuid
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest

from rag_api.main import create_app
from rag_api.shared.config import Config
from rag_pipeline.config import Config as PipeConfig
from rag_pipeline.main import create_app as create_pipeline
from rag_shared import health

DOWN = (503, {"status": "unavailable", "reason": ["db"]})
UP = (200, {"status": "ok"})


@pytest.fixture
def probe(test_dsn, monkeypatch):
    """`check(owner, name, get)`: `name` 은 이 시험만의 데이터베이스이자 계정, `get()` 은 두 주소의 답."""
    monkeypatch.setattr(health, "KEEP_S", 0.0)
    server = urlsplit(os.environ["RAG_TEST_DATABASE_URL"])

    async def run(check):
        name = f"health_{uuid.uuid4().hex[:12]}"
        dsn = server._replace(netloc=f"{name}@{server.hostname}:{server.port}", path=f"/{name}").geturl()
        api, pipe = create_app(), create_pipeline()
        api.state.cfg, pipe.state.cfg = Config(database_url=dsn), PipeConfig(dsn, "raw")

        async def get():
            found = []
            for app, path in ((api, "/health"), (pipe, "/healthz")):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    response = await client.get(path)
                    found.append((response.status_code, response.json()))
            assert found[0] == found[1]
            return found[0]
        owner = await asyncpg.connect(server.geturl())
        try:
            await owner.execute(f"CREATE ROLE {name} LOGIN")
            await owner.execute(f"CREATE DATABASE {name}")
            await check(owner, name, get)
        finally:
            await owner.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            await owner.execute(f"DROP ROLE IF EXISTS {name}")
            await owner.close()
    return lambda check: asyncio.run(run(check))


def test_down_then_up(probe):
    async def check(owner, name, get):
        assert await get() == UP
        await owner.execute(f"DROP DATABASE {name} WITH (FORCE)")
        assert await get() == DOWN
        await owner.execute(f"CREATE DATABASE {name}")
        assert await get() == UP
    probe(check)


def test_every_seat_taken_is_still_an_answer(probe):
    async def check(owner, name, get):
        await owner.execute(f"ALTER ROLE {name} CONNECTION LIMIT 0")
        assert await get() == UP
    probe(check)


def test_asking_leaves_no_session_behind(probe):
    async def check(owner, name, get):
        for _ in range(5):
            assert await get() == UP
        async with asyncio.timeout(5):
            while await owner.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = $1", name):
                await asyncio.sleep(0.02)
    probe(check)
