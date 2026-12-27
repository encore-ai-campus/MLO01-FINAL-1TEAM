"""앱이 켜진 채 다시 읽는 주기 작업: 한 번의 시도에 시간 제한이 있어 응답 없는 연결 뒤에도 다음 주기에 다시 읽음."""
import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fakes import settings_snapshot

from rag_api import main as api_main
from rag_api.settings import snapshot
from rag_pipeline import main as pipe_main, settings_snapshot as pipe_snapshot

WAIT_S = 5  # 끊기는 변형이 무한 대기가 아니라 TimeoutError 로 실패하게


async def _forever(*_args, **_kwargs):
    await asyncio.Event().wait()


class HangingPool:
    """첫 연결 얻기는 응답하지 않고(멈춘 연결), 뒤로는 연결을 줌."""

    def __init__(self):
        self.calls = 0

    @asynccontextmanager
    async def acquire(self):
        self.calls += 1
        if self.calls == 1:
            await _forever()
        yield "conn"


def _run_until(loop_coro, done) -> None:
    async def go():
        task = asyncio.create_task(loop_coro)
        while not done():
            await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(asyncio.wait_for(go(), WAIT_S))


def _timeouts(caplog, event: str) -> list:
    return [r for r in caplog.records if getattr(r, "event", None) == event and r.code == "TimeoutError"]


def test_app_settings_refresh_retries_after_a_stuck_connection(monkeypatch, caplog):
    async def load(conn, *, current=None):
        return settings_snapshot(active_pack="base", conn=conn)
    monkeypatch.setattr(snapshot, "load_app_snapshot", load)
    app = SimpleNamespace(state=SimpleNamespace(settings_snapshot=None))
    with caplog.at_level(logging.WARNING):
        _run_until(api_main._refresh_settings(app, HangingPool(), 0.01, 0.05), lambda: app.state.settings_snapshot is not None)
    assert app.state.settings_snapshot.conn == "conn"
    assert len(_timeouts(caplog, "settings.refresh_failed")) == 1


def test_app_ontology_refresh_retries_after_a_stuck_connection(monkeypatch, caplog):
    seen = []

    async def reload(conn):
        seen.append(conn)
    monkeypatch.setattr(api_main.ontology, "reload_if_changed", reload)
    with caplog.at_level(logging.WARNING):
        _run_until(api_main._refresh_ontology(HangingPool(), 0.01, 0.05, api_main._nothing), lambda: bool(seen))
    assert len(_timeouts(caplog, "ontology.refresh_failed")) == 1


def test_app_term_stats_refresh_retries_after_a_stuck_read(monkeypatch, caplog):
    calls = []

    async def refresh(index):
        calls.append(index)
        if len(calls) == 1:
            await _forever()
    monkeypatch.setattr(api_main.term_stats, "refresh", refresh)
    with caplog.at_level(logging.WARNING):
        _run_until(api_main._refresh_term_stats("kw", 0.01, 0.05), lambda: len(calls) >= 2)
    assert len(_timeouts(caplog, "term_stats.refresh_failed")) == 1


def test_pipe_settings_refresh_retries_after_a_stuck_connection(monkeypatch, caplog):
    async def load(conn, *, current=None):
        return SimpleNamespace(conn=conn)
    monkeypatch.setattr(pipe_snapshot, "load_pipe_snapshot", load)
    app = SimpleNamespace(state=SimpleNamespace(settings_snapshot=None))
    with caplog.at_level(logging.WARNING):
        _run_until(pipe_main._refresh_settings(app, HangingPool(), 0.05), lambda: app.state.settings_snapshot is not None)
    assert len(_timeouts(caplog, "settings.refresh_failed")) == 1


def test_a_stuck_read_does_not_hold_up_the_next_save_and_is_dropped_when_it_ends_late(monkeypatch):
    """먼저 시작한 읽기가 멈춰 있어도 저장 직후 갱신은 기다리지 않고 적용되고, 늦게 끝난 그 읽기는 적용하지 않고 자기 결과만 돌려줌."""
    gate = asyncio.Event()

    async def load(conn, *, current=None):
        if conn == "stuck":
            await gate.wait()
        return settings_snapshot(active_pack="base", conn=conn)
    monkeypatch.setattr(snapshot, "load_app_snapshot", load)
    cfg = SimpleNamespace(settings_refresh_s=1, db_connect_timeout_s=0.01)
    app = SimpleNamespace(state=SimpleNamespace(cfg=cfg, settings_snapshot=None))

    async def go():
        stuck = asyncio.create_task(snapshot.reload_app_snapshot(app, "stuck"))
        await asyncio.sleep(0.01)
        assert await asyncio.wait_for(snapshot.refresh_app_snapshot(app, "saved"), 0.5) is True  # 상한(1초)보다 먼저
        assert app.state.settings_snapshot.conn == "saved"
        gate.set()
        assert (await stuck).conn == "stuck"  # 팩 조회 · 전환은 자기가 읽은 것으로 답함
        assert app.state.settings_snapshot.conn == "saved"
        assert await snapshot.refresh_app_snapshot(app, "next") is True
        assert app.state.settings_snapshot.conn == "next"

    asyncio.run(asyncio.wait_for(go(), WAIT_S))


def test_refresh_after_a_save_gives_up_within_its_limit(monkeypatch, caplog):
    monkeypatch.setattr(snapshot, "load_app_snapshot", _forever)
    cfg = SimpleNamespace(settings_refresh_s=0.05, db_connect_timeout_s=0.01)
    app = SimpleNamespace(state=SimpleNamespace(cfg=cfg, settings_snapshot="이전 스냅샷"))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(asyncio.wait_for(snapshot.refresh_app_snapshot(app, "conn"), WAIT_S)) is False
    assert app.state.settings_snapshot == "이전 스냅샷"
    assert len(_timeouts(caplog, "settings.refresh_failed")) == 1
