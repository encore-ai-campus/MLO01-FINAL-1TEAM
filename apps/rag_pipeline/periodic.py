"""워커의 배경 루프: 주기마다 한 바퀴. 한 바퀴의 실패는 적고 버림."""
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from logging import Logger

from rag_pipeline.storage import storage_error_name


@dataclass(frozen=True)
class Failure:
    """한 바퀴를 끝내지 못했을 때의 운영 로그."""
    log: Logger
    message: str
    event: str


async def repeat(period_s: float, cycle: Callable[[], Awaitable[object]], failure: Failure) -> None:
    while True:
        await asyncio.sleep(period_s)
        try:
            await cycle()
        except Exception as exc:  # noqa: BLE001 — 다음 바퀴에 다시
            failure.log.warning(failure.message, extra={"event": failure.event, "code": storage_error_name(exc)})
