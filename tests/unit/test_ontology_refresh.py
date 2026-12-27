"""사전 주기 다시 읽기 작업(`main._refresh_ontology`, 경계 계약 2.6 "5초마다 지문을 읽는다")."""
import asyncio
import logging
from contextlib import asynccontextmanager

from rag_api import main


WAIT_S = 5  # 루프가 안 돌거나 안 끝나는 변형이 무한 대기가 아니라 TimeoutError 로 실패하게


class FakePool:
    @asynccontextmanager
    async def acquire(self):
        yield "conn"


def run_loop(monkeypatch, reload, ticks, every_s=0.01):
    calls = []

    async def fake(conn):
        calls.append(conn)
        return await reload(len(calls))
    monkeypatch.setattr(main.ontology, "reload_if_changed", fake)

    async def go():
        task = asyncio.create_task(main._refresh_ontology(FakePool(), every_s, 1.0, main._nothing))
        while len(calls) < ticks:
            await asyncio.sleep(every_s)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return task.cancelled()
    assert asyncio.run(asyncio.wait_for(go(), WAIT_S)) is True  # 취소하면 끝남(앱이 끝날 때 정리). 변형이 멈추지 않고 실패로 드러나게 시간 상한
    return calls


def test_the_loop_reads_the_fingerprint_every_period(monkeypatch):
    async def reload(n):
        return False
    assert run_loop(monkeypatch, reload, ticks=3)[:3] == ["conn"] * 3


def test_a_failure_is_logged_without_its_text_and_the_loop_goes_on(monkeypatch, caplog):
    async def reload(n):
        if n == 1:
            raise RuntimeError("비밀 경로 /secret/path")
        return True
    with caplog.at_level(logging.WARNING, logger="rag_api.main"):
        calls = run_loop(monkeypatch, reload, ticks=3)
    assert len(calls) >= 3  # 한 번 실패해도 다음 주기에 또 읽음
    rec = [r for r in caplog.records if getattr(r, "event", "") == "ontology.refresh_failed"]
    assert len(rec) == 1 and rec[0].code == "RuntimeError"
    assert "secret" not in rec[0].getMessage() and "RuntimeError" in rec[0].getMessage()
