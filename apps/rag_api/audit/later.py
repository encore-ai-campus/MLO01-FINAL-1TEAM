"""응답 경로 밖에서 DB 에 쓰기: 열람 · 거부 감사와 답변 기록이 같이 씀. 쓰는 함수가 실패를 스스로 로그로 남기고 예외를 올리지 않아야 함."""
import asyncio
import weakref
from collections.abc import Awaitable, Callable

AUDIT_CONCURRENCY = 4  # 동시에 쓰는 줄 상한(DB 연결을 다 쓰지 않게)
_pending: set[asyncio.Task] = set()  # 쓰기 작업의 참조(끝나면 빠짐). 작업이 도중에 치워지지 않게
_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # 이벤트 루프마다 세마포어(시험은 루프를 여러 번 만듦)


def write_later(write: Callable[[], Awaitable[None]]) -> None:
    """예외로 나가는 403·404 에도 걸려야 해서 BackgroundTasks 가 아니라 asyncio 작업.
    앱이 끝날 때는 lifespan 이 풀을 닫기 전에 drain 으로 남은 줄을 기다림(짧은 시간 상한).
    ponytail: 쌓이는 작업 수에 상한이 없고(동시 쓰기만 AUDIT_CONCURRENCY), 앞 요청이 쓰기를 띄웠는지가 다음 요청 시간에 조금
    (+0.04ms) 남음. 호출 한도(429)를 만들 때 같이 볼 것."""
    loop = asyncio.get_running_loop()

    async def run() -> None:
        if loop not in _slots:
            _slots[loop] = asyncio.Semaphore(AUDIT_CONCURRENCY)
        async with _slots[loop]:
            await write()
    task = loop.create_task(run())
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain() -> None:
    """띄운 쓰기를 모두 기다림(앱이 끝날 때, 시험이 감사 줄을 읽기 전에)."""
    while running := [t for t in _pending if not t.done()]:
        await asyncio.gather(*running)
