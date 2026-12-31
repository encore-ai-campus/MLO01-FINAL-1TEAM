"""요청의 트랜잭션 밖에서 감사를 DB 에 쓰기: 열람 · 거부 감사는 응답 뒤에(`write_later`), 답변 기록은 응답 전에(`write_now`).
연결 · 시간 상한 · 실패 알림을 여기서 맡고, 쓰는 쪽은 SQL 만 앎."""
import asyncio
import weakref
from collections.abc import Awaitable, Callable, Coroutine

from rag_shared.audit import write_failed, writes_lost

AUDIT_CONCURRENCY = 4  # 동시에 쓰는 줄 상한(DB 연결을 다 쓰지 않게)
WRITE_LIMIT_S = 5.0  # 한 번 쓰는 시간 상한(응답 뒤의 쓰기는 연결을 얻은 뒤부터). 잠긴 표 하나가 네 자리를 쥐고 다른 감사까지 멈추지 않게
GIVE_UP_AFTER_S = 0.5  # 응답이 기다리는 쓰기에서, 상한이 지난 뒤 되돌리기와 연결 반납을 더 기다리는 시간. 0 이면 알림이 응답보다 늦음
_pending: dict[asyncio.Task, tuple[str, str]] = {}  # 쓰기 작업 → (감사 종류, 요청 번호). 끝나면 빠짐. 작업이 도중에 치워지지 않게
_slots: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # 이벤트 루프마다 세마포어(시험은 루프를 여러 번 만듦)


def write_later(pool, action: str, trace_id: str, write: Callable[..., Awaitable]) -> None:
    """`write(conn)` 을 응답 뒤에 부름. 쓰지 못하면(만드는 중의 오류 · 시간 상한도) `audit.write_failed` 로 알리고 응답은 그대로.
    연결을 기다리는 시간은 재지 않음: 바쁠 때 멀쩡한 줄을 잃지 않게.
    예외로 나가는 403·404 에도 걸려야 해서 BackgroundTasks 가 아니라 asyncio 작업.
    ponytail: 쌓이는 작업 수에 상한이 없음(동시 쓰기만 AUDIT_CONCURRENCY). 호출 한도(429)를 만들 때 같이 볼 것.
    ponytail: 앞 요청이 띄운 감사의 커밋이 디스크에 쓰이는 동안 다음 요청이 1 ~ 3ms 늦을 수 있음. 거부 감사 뒤라면 볼 수 없는
    문서가 있는지 드러나는 길이 됨. `dev` 부터 있던 것이고 따로 고침(감사 설계 문서 3절)."""
    loop = asyncio.get_running_loop()
    slots = _slots.setdefault(loop, asyncio.Semaphore(AUDIT_CONCURRENCY))

    async def run() -> None:
        try:
            async with slots, pool.acquire() as conn, asyncio.timeout(WRITE_LIMIT_S):
                await write(conn)
        except Exception as e:  # CancelledError 는 BaseException 이라 그대로 올라감
            write_failed(action, trace_id, e)
    _start(run(), action, trace_id)


async def write_now(pool, action: str, trace_id: str, write: Callable[..., Awaitable], *, first: Callable[[], None] | None = None) -> bool:
    """`write(conn)` 을 부르고 끝날 때까지 기다려 썼는지를 돌려줌. 쓰지 못하면 `audit.write_failed` 로 알리고 예외는 내지 않음.
    `first` 는 DB 연결을 얻기 전에 다른 스레드에서 부르는 계산(그림자 점수 등): 이벤트 루프를 막지 않고 연결도 붙잡지 않음.
    응답이 기다리므로 연결을 얻는 시간까지 `WRITE_LIMIT_S` 안이고, DB 가 답을 멈춰 끊는 것도 끝나지 않으면
    `GIVE_UP_AFTER_S` 뒤에 False(쓰기는 계속 돌아 알림은 그것이 끝날 때). 따로 띄운 작업이라 요청이 끊겨도(MCP 는 연결이 끊기면 처리도 멈춤) 끝까지 씀."""
    async def run() -> bool:
        try:
            async with asyncio.timeout(WRITE_LIMIT_S):
                if first is not None:
                    await asyncio.to_thread(first)
                async with pool.acquire() as conn:
                    await write(conn)
            return True
        except Exception as e:
            write_failed(action, trace_id, e)
            return False
    task = _start(run(), action, trace_id)
    done, _ = await asyncio.wait({task}, timeout=WRITE_LIMIT_S + GIVE_UP_AFTER_S)  # 기다리는 쪽이 취소돼도 작업은 취소하지 않음
    return any(not t.cancelled() and t.result() for t in done)  # 앱이 끝나며 `drain` 이 멈춘 쓰기도 못 쓴 것


def _start(writing: Coroutine, action: str, trace_id: str) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(writing)
    _pending[task] = action, trace_id
    task.add_done_callback(_pending.pop)
    return task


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
