"""답변 LLM 부르기. 넘기지 않은 근거를 인용한 답은 쓰지 않고 한 번 더 부르며, 그래도 그러면 실패로 알림(QA 기준서 2026-12-01 1.2절)."""
import asyncio
import logging

from rag_api.qa.prompt import LLMAnswer, stray
from rag_api.shared.llm import LLMClient, LLMFailed
from rag_api.shared.llm_policy import InputScope

log = logging.getLogger(__name__)

RETRY_MIN_S = 5.0  # 남은 시간이 이보다 짧으면 다시 부르지 않음(끝까지 쓰지 못할 답을 기다리게 하지 않게)


async def generate(llm: LLMClient, prompt: list[dict], scope: InputScope | None, sent: list[str], limit_s: float) -> LLMAnswer:
    """`sent` 는 넘긴 근거의 chunk_id. 두 번을 부르면 합쳐 `limit_s` 안: 둘째의 상한은 남은 시간(자리를 기다리는 시간도 셈)."""
    clock = asyncio.get_running_loop().time
    deadline = clock() + limit_s
    out = await llm.parse(prompt, LLMAnswer, scope=scope)
    wrong = stray(out, sent)
    if not wrong:
        return out
    log.warning("넘기지 않은 근거를 인용한 답 문장 %d개 가운데 %d개", len(out.answer), wrong,
                extra={"event": "qa.citation_invalid", "trace_id": scope.trace_id if scope else None})
    if deadline - clock() >= RETRY_MIN_S:
        out = await _again(llm, prompt, scope, deadline)
        if not stray(out, sent):
            return out
    raise LLMFailed("LLM_UNAVAILABLE", "citation_invalid", sent=True)


async def _again(llm: LLMClient, prompt: list[dict], scope: InputScope | None, deadline: float) -> LLMAnswer:
    try:
        async with asyncio.timeout_at(deadline):
            return await llm.parse(prompt, LLMAnswer, scope=scope)
    except TimeoutError:
        raise LLMFailed("LLM_TIMEOUT", "retry_timeout", sent=True) from None
    except LLMFailed as e:
        e.sent = True  # 근거는 첫 호출 때 이미 나감
        raise
