"""기대는 서버(DB · 저장소 · 모델 서버의 엔진 · 상대 앱)가 살아 있는지를 뒤에서 계속 물어 메모리에 둠.

쓰는 자리는 서버에 묻지 않고 `alive` 만 읽음. 무엇에 어떻게 묻는지는 부르는 앱이 정함: 여기는 DB · 저장소 · HTTP 를 모름.
"""
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from rag_shared import metrics

log = logging.getLogger(__name__)
EVERY_S = 2.0
LIMIT_S = 2.0  # 한 번 묻는 상한. 길어도 죽은 것은 간격 + 상한 둘(6초), 살아난 것은 간격 + 상한(4초) 안에 앎


class Unanswered(Exception):
    """답은 왔는데 일할 수 없다는 답(5xx). `code` 는 로그에 남길 짧은 이름."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Probe:
    """한 곳에 묻기. `ask` 가 상한 안에 예외 없이 끝나면 답한 것이고, 두 번 이어서 답이 없어야 죽음. 묻는 것은 `watch` 하나라 한 번에 하나."""

    def __init__(self, ask: Callable[[], Awaitable[None]], close: Callable[[], Awaitable[None]] | None = None, *,
                 every_s: float | None = None, limit_s: float | None = None) -> None:
        self.alive = True
        self.looked = False  # 한 번이라도 물어봤는지
        self.code: str | None = None  # 마지막으로 답하지 않은 까닭
        self.tell: list[Callable[[], None]] = []
        self._ask, self._close = ask, close
        self._every_s, self._limit_s = every_s or EVERY_S, limit_s or LIMIT_S
        self._hurry = asyncio.Event()
        self._closed = False

    async def _answers(self) -> bool:
        try:
            async with asyncio.timeout(self._limit_s):
                await self._ask()
        except Exception as e:  # 예외 글에는 주소 · 계정이 있을 수 있어 종류만
            self.code = e.code if isinstance(e, Unanswered) else type(e).__name__
            return False
        return True

    async def look(self) -> None:
        self.alive = await self._answers() or await self._answers()
        self.looked = True
        for tell in self.tell:
            tell()

    def hurry(self) -> None:
        """다음 간격을 기다리지 않고 바로 묻게 함."""
        self._hurry.set()

    async def _rest(self) -> None:
        with suppress(TimeoutError):
            async with asyncio.timeout(self._every_s):
                await self._hurry.wait()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._close is not None:
            await self._close()

    async def watch(self) -> None:
        try:
            while True:
                self._hurry.clear()
                await self.look()
                await self._rest()
        finally:
            await self.close()


class ServerState:
    """서버 하나. 물을 곳이 여럿이면 모두 답해야 살아 있음. 첫 답이 오기 전에는 살아 있는 것으로 봄."""

    def __init__(self, name: str, probes: Iterable[Probe]) -> None:
        self.name, self.probes = name, tuple(probes)
        self.alive = True
        self._since, self._started = time.monotonic(), False
        for probe in self.probes:
            probe.tell.append(self._settle)
        metrics.dependency_up(name, True)

    def _settle(self) -> None:
        dead = next((probe for probe in self.probes if not probe.alive), None)
        alive, now = dead is None, time.monotonic()
        if not self._started and all(probe.looked for probe in self.probes):
            self._started = True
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


class ServerStates(dict[str, ServerState]):
    """이 프로세스가 보는 서버들. 들어 있지 않은 서버는 묻지 않는 것이라 살아 있는 것으로 봄."""

    def add(self, name: str, *probes: Probe) -> None:
        self[name] = ServerState(name, probes)

    def alive(self, name: str) -> bool:
        return name not in self or self[name].alive

    def suspect(self, name: str | None) -> None:
        if name in self:
            self[name].suspect()

    def _probes(self) -> list[Probe]:
        return list({id(probe): probe for state in self.values() for probe in state.probes}.values())

    def start(self) -> list[asyncio.Task]:
        """부른 쪽이 끝낼 때 취소하고 기다림."""
        return [asyncio.create_task(probe.watch()) for probe in self._probes()]

    async def close(self) -> None:
        await asyncio.gather(*(probe.close() for probe in self._probes()), return_exceptions=True)


class InThread:
    """스레드에서 묻는 것. 기다리기를 그만두어도 스레드는 남으므로 제 스레드 하나만 씀: 앞의 물음이 끝나야 다음이 시작되고, 다른 일의 스레드를 기다리지 않음."""

    def __init__(self, call: Callable[[], object]) -> None:
        self._call, self._thread = call, ThreadPoolExecutor(1, thread_name_prefix="server-check")

    async def __call__(self) -> None:
        await asyncio.get_running_loop().run_in_executor(self._thread, self._call)

    def close(self, on_close: Callable[[], object] | None = None) -> None:
        if on_close is not None:
            with suppress(RuntimeError):
                self._thread.submit(on_close)
            self._thread.shutdown(wait=False, cancel_futures=False)
            return
        self._thread.shutdown(wait=False, cancel_futures=True)
