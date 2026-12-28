"""상태 주소의 답: 묻는 것은 한 번에 하나, 답은 잠깐 다시 씀, 상한 안에 끝남. 실제 DB 로는 통합 시험 `test_health_db.py`."""
import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
from asgi_client import request
from test_app import app  # noqa: F401  (고정물)
from test_ingestion import make_app

from rag_shared import health


def silent(calls, wait_s=0.0, error=None):
    async def ask():
        calls.append(1)
        await asyncio.sleep(wait_s)
        if error:
            raise error
    return ask


@pytest.mark.parametrize("error, alive", [(None, True), (OSError("db.internal:5432"), False)])
def test_a_hundred_callers_ask_once_and_the_answer_is_kept(monkeypatch, error, alive):
    calls, now = [], [100.0]
    monkeypatch.setattr(health, "time", SimpleNamespace(monotonic=lambda: now[0]))

    async def run():
        answer = health.remembered(silent(calls, 0.01, error))
        assert await asyncio.gather(*(answer() for _ in range(100))) == [alive] * 100
        now[0] += health.KEEP_S - 0.1
        assert await answer() is alive and len(calls) == 1
        now[0] += 0.1
        assert await answer() is alive and len(calls) == 2
    asyncio.run(run())


def test_the_caller_that_leaves_does_not_stop_the_next_one(monkeypatch):
    async def run():
        answer = health.remembered(silent([], 0.05))
        gone = asyncio.create_task(answer())
        await asyncio.sleep(0.01)
        gone.cancel()
        assert await answer() is True
    asyncio.run(run())


@pytest.fixture(params=["/health", "/healthz"])
def asked(request, app):  # noqa: F811
    return (app, "/health") if request.param == "/health" else (make_app(), "/healthz")


def test_a_database_that_accepts_and_says_nothing_is_reported_in_time(asked):
    """부르는 쪽이 2초를 기다림. 물은 뒤에 남는 연결 · 작업이 없음."""
    target, path = asked
    closed = []

    async def run():
        async def nothing(reader, writer):
            closed.append(await reader.read() is not None)  # 상대가 끊어야 끝남
            writer.close()
        server = await asyncio.start_server(nothing, "127.0.0.1", 0)
        dsn = f"postgresql://someone@127.0.0.1:{server.sockets[0].getsockname()[1]}/x"
        target.state.cfg = replace(target.state.cfg, database_url=dsn)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=target), base_url="http://test") as client:
            started = time.monotonic()
            response = await client.get(path)
            took = time.monotonic() - started
        await asyncio.sleep(0.05)
        server.close()
        return response, took
    response, took = asyncio.run(run())
    assert (response.status_code, response.json()) == (503, {"status": "unavailable", "reason": ["db"]})
    assert took < 2 and closed and all(closed)


@pytest.mark.parametrize("error, status", [
    (asyncpg.TooManyConnectionsError("sorry"), 200), (asyncpg.CannotConnectNowError("starting up"), 503), (ConnectionRefusedError("10.0.0.7"), 503)])
def test_a_full_database_has_answered_and_a_starting_one_has_not(asked, monkeypatch, error, status):
    async def connect(*args, **kw):
        raise error
    monkeypatch.setattr(asyncpg, "connect", connect)
    response = request(asked[0], "GET", asked[1])
    assert (response.status_code, response.json()) == (status, {"status": "ok"} if status == 200 else {"status": "unavailable", "reason": ["db"]})
