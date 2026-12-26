"""답변 LLM 부르기. 넘기지 않은 근거를 인용한 답은 쓰지 않고 한 번 더 부르며, 그래도 그러면 실패로 알림(QA 기준서 2026-12-01 1.2절)."""
import asyncio
import logging
from collections.abc import Awaitable, Callable

from rag_api.qa.prompt import CITATION_RETRY, LLMAnswer, stray
from rag_api.shared.llm import LLMFailed

log = logging.getLogger(__name__)

RETRY_MIN_S = 5.0  # 남은 시간이 이보다 짧으면 다시 부르지 않음(끝까지 쓰지 못할 답을 기다리게 하지 않게)


async def generate(call: Callable[..., Awaitable[LLMAnswer]], sent: list[str], limit_s: float, trace_id: str) -> LLMAnswer:
    """`call(*더할 메시지)` 은 LLM 을 한 번 부름. `sent` 는 넘긴 근거의 chunk_id.
    두 번을 부르면 합쳐 `limit_s` 안: 둘째의 상한은 남은 시간(자리를 기다리는 시간도 셈)."""
    clock = asyncio.get_running_loop().time
    deadline = clock() + limit_s
    out = await call()
    wrong = stray(out, sent)
    if not wrong:
        return out
    log.warning("넘기지 않은 근거를 인용한 답 문장 %d개 가운데 %d개", len(out.answer), wrong,
                extra={"event": "qa.citation_invalid", "trace_id": trace_id})
    if deadline - clock() >= RETRY_MIN_S:
        out = await _again(call, deadline)
        if not stray(out, sent):
            return out
    raise LLMFailed("LLM_UNAVAILABLE", "citation_invalid", sent=True)


async def _again(call: Callable[..., Awaitable[LLMAnswer]], deadline: float) -> LLMAnswer:
    try:
        async with asyncio.timeout_at(deadline):
            return await call({"role": "user", "content": CITATION_RETRY})
    except TimeoutError:
        raise LLMFailed("LLM_TIMEOUT", "retry_timeout", sent=True) from None
    except LLMFailed as e:
        e.sent = True  # 근거는 첫 호출 때 이미 나감
        raise
