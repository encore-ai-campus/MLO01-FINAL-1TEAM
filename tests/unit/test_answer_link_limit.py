"""답변과 신고를 잇는 시간 상한은 SAVEPOINT 를 만들고 푸는 문장을 끊지 않음(`trail_store.link`)."""
import asyncio
from uuid import UUID

import pytest

from rag_api.qa import trail_store


@pytest.mark.parametrize("slow", ["made", "released"])
def test_the_limit_does_not_cut_the_savepoint_statements(caplog, monkeypatch, slow):
    """끊기면 바깥 트랜잭션까지 못 쓰게 되어 신고도 남지 않음."""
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

        async def fetch(self, *args):  # 화면에 보인 근거
            return []

    async def move(*args):
        done.append("moved")
        return True
    monkeypatch.setattr(trail_store, "_move", move)
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.05)
    assert asyncio.run(trail_store.link(Conn(), UUID(int=1), "qa-" + "0" * 32, "all")) == trail_store.Link(True)
    assert done == ["made", "moved", "released"] and not caplog.records
