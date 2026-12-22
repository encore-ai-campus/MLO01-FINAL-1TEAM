"""호출 한도 감시 둘은 뜻밖의 예외(정해 둔 저장소 · YAML 오류 밖)에도 끝나지 않고 다음 주기에 다시 함. 취소는 그대로 전달."""
import asyncio
import logging
from types import SimpleNamespace

from rag_shared import rate_limits

WAIT_S = 5


def _run_until(loop_coro, done) -> bool:
    """`done` 이 참이 될 때까지 돌린 뒤 취소. 취소로 끝났으면 True."""
    async def go():
        task = asyncio.create_task(loop_coro)
        while not done():
            await asyncio.sleep(0.005)
            assert not task.done(), task.exception()  # 감시가 조용히 끝나면 실패
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return task.cancelled()
    return asyncio.run(asyncio.wait_for(go(), WAIT_S))


def test_policy_watch_survives_an_unexpected_error(caplog):
    calls = []

    class Limiter:
        reload_seconds = 0.01

        async def verify(self):
            calls.append(1)
            if len(calls) == 1:
                raise RecursionError("깊게 중첩된 값")
    with caplog.at_level(logging.WARNING):
        assert _run_until(rate_limits.watch_policy(Limiter()), lambda: len(calls) >= 2)
    [rec] = [r for r in caplog.records if getattr(r, "event", None) == "rate_limit.sync_failed"]
    assert rec.code == "RecursionError" and "중첩" not in rec.getMessage()


def test_settings_watch_survives_an_unexpected_error(monkeypatch, caplog):
    calls = []

    def read(path):
        calls.append(path)
        raise RecursionError("깊게 중첩된 YAML")
    monkeypatch.setattr(rate_limits, "read_settings", read)
    initial = SimpleNamespace(rate=SimpleNamespace(reload_seconds=0.01))
    with caplog.at_level(logging.WARNING):
        assert _run_until(rate_limits.watch_settings(object(), "api_limits.yaml", initial), lambda: len(calls) >= 2)
    recs = [r for r in caplog.records if getattr(r, "event", None) == "rate_limit.reload_failed"]
    assert recs and all(r.code == "RecursionError" for r in recs)
