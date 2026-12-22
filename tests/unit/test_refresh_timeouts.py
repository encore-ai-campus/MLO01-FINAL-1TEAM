"""앱이 켜진 채 다시 읽는 주기 작업: 한 번의 시도에 시간 제한이 있어 응답 없는 연결 뒤에도 다음 주기에 다시 읽음."""
import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

from rag_api import main as api_main
from rag_api.settings import snapshot
from rag_pipeline import main as pipe_main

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
        return SimpleNamespace(active_pack="base", conn=conn)
    monkeypatch.setattr(api_main, "load_app_snapshot", load)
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
        _run_until(api_main._refresh_ontology(HangingPool(), 0.01, 0.05), lambda: bool(seen))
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
    monkeypatch.setattr(pipe_main, "load_pipe_snapshot", load)
    app = SimpleNamespace(state=SimpleNamespace(settings_snapshot=None))
    with caplog.at_level(logging.WARNING):
        _run_until(pipe_main._refresh_settings(app, HangingPool(), 0.05), lambda: app.state.settings_snapshot is not None)
    assert len(_timeouts(caplog, "settings.refresh_failed")) == 1


def test_refresh_after_a_save_gives_up_within_its_limit(monkeypatch, caplog):
    monkeypatch.setattr(snapshot, "load_app_snapshot", _forever)
    cfg = SimpleNamespace(settings_refresh_s=0.05, db_connect_timeout_s=0.01)
    app = SimpleNamespace(state=SimpleNamespace(cfg=cfg, settings_snapshot="이전 스냅샷"))
    with caplog.at_level(logging.WARNING):
        asyncio.run(asyncio.wait_for(snapshot.refresh_app_snapshot(app, "conn"), WAIT_S))
    assert app.state.settings_snapshot == "이전 스냅샷"
    assert len(_timeouts(caplog, "settings.refresh_failed")) == 1
