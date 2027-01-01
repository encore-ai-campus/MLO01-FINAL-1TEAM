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


def shutdown_lines(caplog):
    return [(r.trace_id, r.getMessage(), r.code) for r in caplog.records if getattr(r, "event", None) == "audit.write_failed"]


def test_shutdown_names_every_request_whose_record_was_lost(caplog):
    """22차 회신 1-1: 감사를 쓰지 못하면 "운영 로그에 `trace_id`로 보완 기록". 앱을 끌 때도 요청마다 한 줄."""
    async def go():
        pool = Pool()
        write(pool, "login", takes=0.01)  # 제때 쓴 것은 알리지 않음
        for n in range(5):  # 셋은 쓰는 중, 둘은 자리를 기다림(앞의 하나가 끝나면 하나 더 씀)
            later.write_later(pool, "doc_view", f"doc-{n}", lambda conn: asyncio.sleep(60))
        for action in ("acl_denied", "qa_answer"):  # 한 요청이 둘을 잃음
            later.write_later(pool, action, "qa-1", lambda conn: asyncio.sleep(60))
        await later.drain(0.2)
        assert pool.written == ["login"] and not pool.free.locked() and not later._pending
    run(go)
    message = "앱이 끝날 때까지 감사 로그를 쓰지 못함 action=%s"
    assert sorted(shutdown_lines(caplog)) == [
        *((f"doc-{n}", message % "doc_view", "SHUTDOWN") for n in range(5)), ("qa-1", message % "acl_denied,qa_answer", "SHUTDOWN")]


def test_kinds_lost_by_one_request_are_named_in_the_order_they_were_left(caplog):
    kinds = [f"kind-{n}" for n in (3, 0, 7, 5, 1, 6, 2, 4)]  # 여덟이면 차례를 정하지 않은 채로 우연히 맞기 어려움

    async def go():
        for kind in kinds:
            later.write_later(Pool(), kind, "qa-1", lambda conn: asyncio.sleep(60))
        await later.drain(0.05)
    run(go)
    (line,) = shutdown_lines(caplog)
    assert line[1].endswith("action=" + ",".join(kinds))


def test_shutdown_is_quiet_when_everything_was_written(caplog):
    async def go():
        pool = Pool()
        for _ in range(6):
            write(pool, "qa_answer", 0.01)
        await later.drain(0.2)
        assert len(pool.written) == 6
    run(go)
    assert shutdown_lines(caplog) == []
