"""요청의 트랜잭션 밖에서 쓰는 틀(`audit/later.py`): 멈춘 쓰기가 다른 감사를 막지 않고, 잃은 것은 늘 알림."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from rag_api.audit import later


class Pool:
    """연결 `size` 개. 쓴 이름을 모음."""
    def __init__(self, size=10):
        self.size, self.written = size, []

    @asynccontextmanager
    async def acquire(self):
        self.free = getattr(self, "free", None) or asyncio.Semaphore(self.size)
        async with self.free:
            yield self


def write(pool, name, takes=0.0):
    async def go(conn):
        await asyncio.sleep(takes)
        pool.written.append(name)
    later.write_later(pool, name, f"doc-{name}", go)


def alarms(caplog):
    return [(r.getMessage(), r.code) for r in caplog.records if getattr(r, "event", None) == "audit.write_failed"]


def run(go):
    asyncio.run(asyncio.wait_for(go(), 5))


def test_stuck_writes_give_their_places_back_and_are_reported(caplog, monkeypatch):
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 0.05)

    async def go():
        pool = Pool()
        for _ in range(later.AUDIT_CONCURRENCY):
            write(pool, "qa_answer", takes=60)
        write(pool, "doc_view")
        await later.drain()
        assert pool.written == ["doc_view"]
    run(go)
    assert alarms(caplog) == [("감사 로그를 쓰지 못함 action=qa_answer TimeoutError", "TimeoutError")] * later.AUDIT_CONCURRENCY


def test_waiting_for_a_connection_does_not_count_as_writing(caplog, monkeypatch):
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 0.1)

    async def go():
        pool = Pool(size=1)
        async with pool.acquire():  # 다른 요청이 연결을 다 쥠
            write(pool, "doc_view")
            await asyncio.sleep(0.25)
        await later.drain()
        assert pool.written == ["doc_view"]
    run(go)
    assert alarms(caplog) == []


def test_a_write_the_response_waits_for_counts_the_wait_for_a_connection(caplog, monkeypatch):
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 0.05)

    async def go():
        pool, wrote = Pool(size=1), []

        async def save(conn):
            wrote.append(conn)
        async with pool.acquire():  # 다른 요청이 연결을 다 쥠
            assert await later.write_now(pool, "qa_answer", "qa-1", save) is False
        assert wrote == [] and len(alarms(caplog)) == 1
        assert await later.write_now(pool, "qa_answer", "qa-2", save) is True and wrote == [pool]  # 돌아왔을 때 이미 씀
    run(go)
    assert alarms(caplog) == [("감사 로그를 쓰지 못함 action=qa_answer TimeoutError", "TimeoutError")]


def test_the_response_stops_waiting_when_the_database_does_not_answer(caplog, monkeypatch):
    """상한이 문장을 끊어도 되돌리기와 연결 반납은 DB 의 답을 기다림. 응답은 먼저 나가고, 알림은 그 쓰기가 끝날 때 한 번."""
    monkeypatch.setattr(later, "WRITE_LIMIT_S", 0.05)
    monkeypatch.setattr(later, "GIVE_UP_AFTER_S", 0.05, raising=False)

    async def go():
        answers = asyncio.Event()

        async def save(conn):
            try:
                await asyncio.sleep(60)
            finally:
                await answers.wait()
        assert await asyncio.wait_for(later.write_now(Pool(), "qa_answer", "qa-1", save), 1) is False
        assert alarms(caplog) == []
        answers.set()
        await later.drain()
    run(go)
    assert alarms(caplog) == [("감사 로그를 쓰지 못함 action=qa_answer TimeoutError", "TimeoutError")]


@pytest.mark.parametrize("takes, lost", [(0.01, 0), (60, 6)])
def test_shutdown_reports_how_many_writes_were_lost(caplog, takes, lost):
    async def go():
        pool = Pool()
        for _ in range(6):  # 넷은 쓰는 중, 둘은 자리를 기다림
            write(pool, "qa_answer", takes)
        await later.drain(0.2)
        assert len(pool.written) == 6 - lost and not pool.free.locked()
    run(go)
    assert alarms(caplog) == ([(f"앱이 끝날 때까지 감사 로그를 쓰지 못함 {lost}건", "SHUTDOWN")] if lost else [])
