"""답변과 신고를 잇는 시간 상한(`trail_store.link`): 넘으면 신고를 받지 않음."""
import asyncio
from uuid import UUID

import pytest

from rag_api.qa import trail_store
from rag_shared.errors import ApiError

USER, ANSWER, REQUEST = UUID(int=1), "qa-" + "0" * 32, "req-" + "1" * 32


class Conn:
    async def fetch(self, *args):  # 화면에 보인 근거
        return []


def link(monkeypatch, takes_s: float) -> trail_store.Link:
    async def move(*args):
        await asyncio.sleep(takes_s)
        return True
    monkeypatch.setattr(trail_store, "_move", move)
    monkeypatch.setattr(trail_store, "LINK_LIMIT_S", 0.05)
    return asyncio.run(trail_store.link(Conn(), USER, ANSWER, REQUEST))


def test_a_link_within_the_limit(caplog, monkeypatch):
    assert link(monkeypatch, 0) == trail_store.Link(True) and not caplog.records


def test_a_link_over_the_limit_is_a_503_with_one_line(caplog, monkeypatch):
    with pytest.raises(ApiError) as refused:
        link(monkeypatch, 5)
    assert (refused.value.http_status, refused.value.code) == (503, "SERVICE_UNAVAILABLE")
    assert refused.value.__cause__ is None  # 있으면 오류 처리기가 같은 실패를 한 줄 더 적음
    (line,) = caplog.records
    assert (line.event, line.trace_id, line.code) == ("feedback.link_failed", REQUEST, "TimeoutError") and ANSWER in line.getMessage()
    assert str(USER) not in str(vars(line))
