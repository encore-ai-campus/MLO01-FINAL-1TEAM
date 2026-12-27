"""응답 경로 밖에서 DB 에 쓰기: 열람 · 거부 감사와 답변 기록이 같이 씀. 자리 · 연결 · 시간 상한 · 실패 알림을 여기서 맡고, 쓰는 쪽은 SQL 만 앎."""
import asyncio
import weakref
from collections.abc import Awaitable, Callable

from rag_shared.audit import write_failed, writes_lost

AUDIT_CONCURRENCY = 4  # 동시에 쓰는 줄 상한(DB 연결을 다 쓰지 않게)
WRITE_LIMIT_S = 5.0  # 연결을 얻은 뒤 한 번 쓰는 시간 상한. 잠긴 표 하나가 네 자리를 쥐고 다른 감사까지 멈추지 않게
_pending: dict[asyncio.Task, tuple[str, str]] = {}  # 쓰기 작업 → (감사 종류, 요청 번호). 끝나면 빠짐. 작업이 도중에 치워지지 않게
_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # 이벤트 루프마다 세마포어(시험은 루프를 여러 번 만듦)


def write_later(pool, action: str, trace_id: str, write: Callable[..., Awaitable], *, first: Callable[[], None] | None = None) -> None:
    """`write(conn)` 을 응답 뒤에 부름. 쓰지 못하면(만드는 중의 오류 · 시간 상한도) `audit.write_failed` 로 알리고 응답은 그대로.
    연결을 기다리는 시간은 재지 않음: 바쁠 때 멀쩡한 줄을 잃지 않게.
    `first` 는 자리와 연결을 얻기 전에 다른 스레드에서 부르는 계산: 그동안 다른 요청의 응답과 다른 감사가 기다리지 않음.
    예외로 나가는 403·404 에도 걸려야 해서 BackgroundTasks 가 아니라 asyncio 작업.
    ponytail: 쌓이는 작업 수에 상한이 없고(동시 쓰기만 AUDIT_CONCURRENCY), 앞 요청이 쓰기를 띄웠는지가 다음 요청 시간에 조금
    (+0.04ms) 남음. 호출 한도(429)를 만들 때 같이 볼 것."""
    loop = asyncio.get_running_loop()
    slots = _slots.setdefault(loop, asyncio.Semaphore(AUDIT_CONCURRENCY))

    async def run() -> None:
        try:
            if first is not None:
                await asyncio.to_thread(first)
            async with slots, pool.acquire() as conn, asyncio.timeout(WRITE_LIMIT_S):
                await write(conn)
        except Exception as e:  # CancelledError 는 BaseException 이라 그대로 올라감
            write_failed(action, trace_id, e)
    task = loop.create_task(run())
    _pending[task] = action, trace_id
    task.add_done_callback(_pending.pop)


async def drain(limit_s: float | None = None) -> None:
    """띄운 쓰기를 모두 기다림(시험이 감사 줄을 읽기 전에). 앱이 끝날 때는 풀을 닫기 전에 `limit_s` 까지만:
    넘으면 남은 쓰기를 멈추고 어느 요청의 무엇을 잃었는지 알림."""
    while running := [t for t in _pending if not t.done()]:
        _, late = await asyncio.wait(running, timeout=limit_s)
        cut = {task: what for task, what in _pending.items() if task in late}  # 맡긴 차례(late 는 집합이라 차례가 없음)
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)  # 쥐고 있던 연결을 돌려줄 때까지
        writes_lost([what for task, what in cut.items() if task.cancelled()])
