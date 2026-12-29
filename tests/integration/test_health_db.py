"""상태 주소가 실제 DB 를 봄: 내려가면 503, 올라오면 200, 자리가 다 차면 200. 시험마다 제 데이터베이스와 제 계정이라 다른 시험에 닿지 않음."""
import asyncio
import os
import time
import uuid
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
from engine_server import ask_now, engines
from test_api_policy_recovery import ADMIN, RecordingPipe
from test_api_policy_settings import _resolver
from test_api_rate_limits import http, isolated_db
from test_api_settings import _base_app_env, _base_pipe_env, _seed_base
from test_api_settings_stuck_read import HoldingProxy

from rag_api.main import create_app
from rag_api.server_check import app_states
from rag_api.shared.config import Config
from rag_pipeline.main import create_app as create_pipeline
from rag_pipeline.reservation_locks import LOCK_SESSION
from rag_shared import server_state
from rag_shared.database_gate import DatabaseCheck
from rag_shared.server_state import ServerStates
from rag_shared.text_reading.settings import TextReadingSettings

DOWN = (503, {"status": "unavailable", "reason": ["db"]})
UP = (200, {"status": "ok"})


@pytest.fixture
def probe(test_dsn, monkeypatch):
    """`check(owner, name, get)`: `name` 은 이 시험만의 데이터베이스이자 계정, `get()` 은 지금 물은 뒤의 두 주소의 답."""
    monkeypatch.setattr(server_state, "LIMIT_S", 1.0)
    server = urlsplit(os.environ["RAG_TEST_DATABASE_URL"])

    async def run(check, watched):
        name = f"health_{uuid.uuid4().hex[:12]}"
        dsn = server._replace(netloc=f"{name}@{server.hostname}:{server.port}", path=f"/{name}").geturl()
        api, pipe = create_app(), create_pipeline()
        api.state.servers = app_states(Config(database_url=dsn, vector_channel_enabled=False), TextReadingSettings(), None)
        pipe.state.servers = ServerStates()
        pipe.state.servers.add("db", DatabaseCheck(dsn, LOCK_SESSION).probe)

        async def ask(app, path):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get(path)
                return response.status_code, response.json()

        async def get(known=False):
            found = []
            for app, path in ((api, "/health"), (pipe, "/healthz")):
                if not known:
                    await ask_now(app.state.servers["db"])
                found.append(await ask(app, path))
            assert found[0] == found[1]
            return found[0]
        owner = await asyncpg.connect(server.geturl())
        try:
            await owner.execute(f"CREATE ROLE {name} LOGIN")
            await owner.execute(f"CREATE DATABASE {name}")
            tasks = [task for app in (api, pipe) for task in app.state.servers.start()] if watched else []
            await check(owner, name, get)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for app in (api, pipe):
                await app.state.servers["db"].probes[0]._close()
            await owner.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            await owner.execute(f"DROP ROLE IF EXISTS {name}")
            await owner.close()
    return lambda check, watched=False: asyncio.run(run(check, watched))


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


def test_a_cut_session_is_not_a_death(probe):
    """DBA 가 이 세션만 끊음: 붙어 있던 연결로 두 번 물으면 죽음으로 굳음."""
    async def check(owner, name, get):
        assert await get() == UP
        assert await owner.fetchval("SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname = $1", name) == 2
        assert await get() == UP
    probe(check)


def test_a_hundred_calls_ask_the_database_nothing(probe):
    async def check(owner, name, get):
        await get()
        seen = "SELECT array_agg((pid, query_start)::text ORDER BY pid) FROM pg_stat_activity WHERE datname = $1"
        before = await owner.fetchval(seen, name)
        assert await asyncio.gather(*(get(known=True) for _ in range(100))) == [UP] * 100
        assert await owner.fetchval(seen, name) == before and len(before) == 2  # 프로세스마다 붙어 있는 연결 하나
    probe(check)


def test_a_cut_session_is_asked_about_at_once(probe, monkeypatch):
    """DB 가 연결을 끊으면 다음 간격을 기다리지 않음. DB 가 내려갔으면 바로 죽음."""
    monkeypatch.setattr(server_state, "EVERY_S", 60)

    async def check(owner, name, get):
        assert await get() == UP
        await owner.execute(f"DROP DATABASE {name} WITH (FORCE)")
        async with asyncio.timeout(1):
            while await get(known=True) != DOWN:
                await asyncio.sleep(0.01)
    probe(check, watched=True)


class AllHeld(set):
    """켜면 모든 연결이 답을 멈춤(`HoldingProxy.hold`)."""
    on = False

    def __contains__(self, port) -> bool:
        return self.on


def test_a_frozen_database_ends_new_requests_at_the_door_and_the_app_still_stops(monkeypatch):
    """실제로 뜬 앱: 뒤에서 도는 확인이 멈춘 DB 를 알아내고, 풀리면 돌아오고, 멈춘 엔진이 있는 채로도 바로 꺼짐."""
    monkeypatch.setattr(server_state, "EVERY_S", 0.1)
    monkeypatch.setattr(server_state, "LIMIT_S", 0.5)

    async def status_becomes(client, status):
        async with asyncio.timeout(5):
            while (await client.get("/health")).status_code != status:
                await asyncio.sleep(0.02)

    async def run():
        async with isolated_db() as db, engines() as (engine,):
            await _seed_base(db.owner)
            up = urlsplit(db.dsn("rag_app"))
            proxy = HoldingProxy(up.port)
            proxy.hold = AllHeld()
            dsn = up._replace(netloc=f"{up.username}@127.0.0.1:{await proxy.start()}").geturl()
            env = _base_app_env(dsn, {"LLM_BASE_URL": engine.url("/v1"), "LLM_MODEL": "m", "LLM_TIMEOUT_S": "3"})
            for name, value in env.items():
                monkeypatch.setenv(name, value)
            app = create_app(auth_resolver=_resolver(), pipe_sync_client=RecordingPipe())
            tasks = asyncio.all_tasks()
            async with app.router.lifespan_context(app), http(app) as client:
                await status_becomes(client, 200)
                proxy.hold.on = True
                await status_becomes(client, 503)
                async with asyncio.timeout(1):
                    assert (await client.get("/admin/v1/packs", headers=ADMIN)).status_code == 503
                proxy.hold.on = False
                await status_becomes(client, 200)
                assert (await client.get("/admin/v1/packs", headers=ADMIN)).status_code == 200
                engine.silent = True
                async with asyncio.timeout(5):
                    while app.state.servers.alive("llm"):
                        await asyncio.sleep(0.02)
                assert (await client.get("/health")).status_code == 200  # 대신할 동작이 있는 서버는 상태 주소에 넣지 않음
                stopping = time.monotonic()
            assert time.monotonic() - stopping < 2
            assert not [task for task in asyncio.all_tasks() - tasks if "watch" in repr(task.get_coro())]
            assert await db.owner.fetchval("SELECT count(*) FROM pg_stat_activity WHERE usename = 'rag_app' AND datname = current_database()") == 0
            proxy.server.close()
    asyncio.run(asyncio.wait_for(run(), 25))


def test_neither_app_starts_without_the_database(monkeypatch):
    for make, env in ((create_app, _base_app_env), (create_pipeline, _base_pipe_env)):
        for name, value in env("postgresql://rag_app@127.0.0.1:1/x").items():
            monkeypatch.setenv(name, value)
        app = make()

        async def start():
            async with app.router.lifespan_context(app):
                pass
        with pytest.raises(OSError):
            asyncio.run(start())
