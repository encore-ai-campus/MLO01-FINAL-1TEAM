"""상태 주소(`/health` · `/healthz`)의 답. 무엇에 어떻게 묻는지는 부르는 앱이 정함."""
import asyncio
import time
from collections.abc import Awaitable, Callable

ASK_LIMIT_S = 1.5  # 부르는 쪽이 2초(`infra/pipeline/compose.yml`)와 3초(`apps/ui/main.py`)를 기다리므로 그보다 짧아야 이유가 전해짐
KEEP_S = 5.0  # 로그인 없는 주소라 부를 때마다 묻지 않음


def remembered(ask: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[bool]]:
    """`ask` 가 상한 안에 예외 없이 끝나면 참. 답을 KEEP_S 동안 다시 쓰고, 묻는 것은 한 번에 하나."""
    asking, alive, until = asyncio.Lock(), False, 0.0

    async def answer() -> bool:
        nonlocal alive, until
        async with asking:
            if time.monotonic() < until:
                return alive
            try:
                async with asyncio.timeout(ASK_LIMIT_S):
                    await ask()
                alive = True
            except Exception:  # 예외 글에는 주소 · 계정이 있을 수 있어 어디에도 적지 않음
                alive = False
            until = time.monotonic() + KEEP_S
            return alive
    return answer
