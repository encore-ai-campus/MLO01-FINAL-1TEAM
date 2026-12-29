"""답변과 신고를 잇는 시간 상한은 SAVEPOINT 를 만들고 푸는 문장을 끊지 않음(`trail_store._try`)."""
import asyncio

import pytest

from rag_api.qa.trail_store import _try


@pytest.mark.parametrize("slow", ["made", "released"])
def test_the_limit_does_not_cut_the_savepoint_statements(caplog, slow):
    """끊기면 바깥 트랜잭션까지 못 쓰게 되거나(`made`), 줄은 들어갔는데 실패로 알아 한 번 더 넣음(`released`)."""
    done = []

    class Savepoint:
        async def say(self, what):
            await asyncio.sleep(0.1 if what == slow else 0)
            done.append(what)

        async def __aenter__(self):
            await self.say("made")

        async def __aexit__(self, kind, *_):
            await self.say("rolled back" if kind else "released")

    class Conn:
        transaction = Savepoint

    async def step():
        done.append("step")
        return True

    async def run():
        return await _try(Conn(), "qa-" + "0" * 32, asyncio.get_running_loop().time() + 0.05, step)
    assert asyncio.run(run()) is True
    assert done == ["made", "step", "released"] and not caplog.records
