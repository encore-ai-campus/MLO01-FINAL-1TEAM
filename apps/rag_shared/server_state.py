"""기대는 서버(DB · 저장소 · 모델 서버의 엔진 · 상대 앱)가 살아 있는지를 뒤에서 계속 물어 메모리에 둠.

쓰는 자리는 서버에 묻지 않고 `alive` 만 읽음. 무엇에 어떻게 묻는지는 부르는 앱이 정함: 여기는 DB · 저장소 · HTTP 를 모름.
"""
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from typing import Any

from rag_shared import metrics

log = logging.getLogger(__name__)
EVERY_S = 2.0
LIMIT_S = 2.0  # 한 번 묻는 상한. 죽은 것은 길어도 간격 + 상한 둘(6초) 안에, 살아난 것은 간격 안에 앎


class Unanswered(Exception):
    """답은 왔는데 일할 수 없다는 답(5xx). `code` 는 로그에 남길 짧은 이름."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Probe:
    """한 곳에 묻기. `ask` 가 상한 안에 예외 없이 끝나면 답한 것. 묻는 것은 한 번에 하나이고, 두 번 이어서 답이 없어야 죽음."""

    def __init__(self, ask: Callable[[], Awaitable[None]], close: Callable[[], Awaitable[None]] | None = None, *,
                 every_s: float | None = None, limit_s: float | None = None) -> None:
        self.alive = True
        self.code: str | None = None  # 마지막으로 답하지 않은 까닭
        self.tell: list[Callable[[], None]] = []
        self._ask, self._close = ask, close
        self._every_s, self._limit_s = every_s or EVERY_S, limit_s or LIMIT_S
        self._one_at_a_time, self._hurry = asyncio.Lock(), asyncio.Event()
        self._looked_at = float("-inf")

    async def _answers(self) -> bool:
        try:
            async with asyncio.timeout(self._limit_s):
                await self._ask()
        except Exception as e:  # 예외 글에는 주소 · 계정이 있을 수 있어 종류만
            self.code = getattr(e, "code", None) if isinstance(e, Unanswered) else type(e).__name__
            return False
        return True

    async def look(self, since: float) -> None:
        """`since` 뒤에 물은 답이 없으면 지금 물음."""
        async with self._one_at_a_time:
            if self._looked_at >= since:
                return
            looked_at = time.monotonic()
            self.alive = await self._answers() or await self._answers()
            self._looked_at = looked_at
        for tell in self.tell:
            tell()

    def hurry(self) -> None:
        """다음 간격을 기다리지 않고 바로 묻게 함."""
        self._hurry.set()

    async def _rest(self) -> None:
        with suppress(TimeoutError):
            async with asyncio.timeout(self._every_s):
                await self._hurry.wait()

    async def watch(self) -> None:
        try:
            while True:
                self._hurry.clear()
                await self.look(time.monotonic())
                await self._rest()
        finally:
            if self._close is not None:
                await self._close()


class ServerState:
    """서버 하나. 물을 곳이 여럿이면 모두 답해야 살아 있음. 첫 답이 오기 전에는 살아 있는 것으로 봄."""

    def __init__(self, name: str, probes: Iterable[Probe]) -> None:
        self.name, self.probes = name, tuple(probes)
        self.alive = True
        self._since: float | None = None  # 처음 답을 받기 전에는 None
        for probe in self.probes:
            probe.tell.append(self._settle)
        metrics.dependency_up(name, True)

    def _settle(self) -> None:
        dead = next((probe for probe in self.probes if not probe.alive), None)
        alive, now, first = dead is None, time.monotonic(), self._since is None
        if first:
            self._since = now
            log.info("서버 상태 확인을 시작함: %s 살아 있음=%s", self.name, alive, extra={"event": "startup.dependency", "code": self.name})
        if alive == self.alive:
            return
        if alive:
            log.info("서버가 살아남: %s, %.0f초 동안 죽어 있었음", self.name, now - self._since, extra={"event": "dependency.up", "code": self.name})
        else:
            log.warning("서버가 죽음: %s(%s)", self.name, dead.code, extra={"event": "dependency.down", "code": self.name})
        self.alive, self._since = alive, now
        metrics.dependency_up(self.name, alive)

    def suspect(self) -> None:
        """실제 요청이 접속 실패 · 시간 초과 · 5xx 로 실패함: 바로 묻게 함."""
        for probe in self.probes:
            probe.hurry()

    async def confirm(self) -> bool:
        """실제 요청이 실패한 바로 뒤의 상태: 지금부터 물은 답을 기다림."""
        now = time.monotonic()
        await asyncio.gather(*(probe.look(now) for probe in self.probes))
        return self.alive


class ServerStates(dict[str, ServerState]):
    """이 프로세스가 보는 서버들. 들어 있지 않은 서버는 묻지 않는 것이라 살아 있는 것으로 봄."""

    def add(self, name: str, *probes: Probe) -> None:
        self[name] = ServerState(name, probes)

    def alive(self, name: str) -> bool:
        return name not in self or self[name].alive

    def suspect(self, name: str) -> None:
        if name in self:
            self[name].suspect()

    def start(self) -> list[asyncio.Task]:
        """부른 쪽이 끝낼 때 취소하고 기다림."""
        probes = {id(probe): probe for state in self.values() for probe in state.probes}
        return [asyncio.create_task(probe.watch()) for probe in probes.values()]


class InThread:
    """스레드에서 묻는 것. 기다리기를 그만두어도 스레드는 남으므로, 앞의 스레드가 끝난 뒤에만 새로 시작함."""

    def __init__(self, call: Callable[[], object]) -> None:
        self._call = call
        self._running: asyncio.Task | None = None

    async def __call__(self) -> None:
        if self._running is not None:
            await asyncio.wait({self._running})
        self._running = running = asyncio.create_task(asyncio.to_thread(self._call))
        running.add_done_callback(lambda task: task.cancelled() or task.exception())  # 아무도 기다리지 않게 된 실패
        await asyncio.wait({running})
        running.result()


class OverOneConnection:
    """붙어 있는 연결 하나로 묻는 것. 답하지 않은 연결은 버려, 바로 뒤의 두 번째는 새 연결로 물음. 쉬는 동안 상대가 끊으면 바로 물음."""

    def __init__(self, connect: Callable[[], Awaitable[Any]], *, full: type[Exception]) -> None:
        """`full` 은 자리가 없다는 답: 서버가 답한 것."""
        self._connect, self._full = connect, full
        self._conn: Any = None
        self.probe = Probe(self, self.close)

    async def __call__(self) -> None:
        conn, self._conn = self._conn, None
        try:
            conn = conn or await self._open()
            await conn.fetchval("SELECT 1")
        except self._full:
            return
        except BaseException:
            if conn is not None:
                conn.terminate()  # 멈춘 서버는 close() 에도 답하지 않음
            raise
        self._conn = conn

    async def _open(self) -> Any:
        conn = await self._connect()
        conn.add_termination_listener(self._ended)
        return conn

    def _ended(self, conn: Any) -> None:
        """연결이 끝날 때마다 불림(우리가 닫은 때도). 우리가 닫는 것은 먼저 손에서 놓은 뒤라 여기 있는 것은 상대가 끊은 것."""
        if conn is self._conn:
            self._conn = None
            self.probe.hurry()

    async def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.terminate()
