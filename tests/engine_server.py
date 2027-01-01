"""흉내 엔진(vLLM · Ollama · PaddleX 의 앞단): 상태 주소에 답하고, 받은 요청을 모두 적음. 같은 포트로 껐다 켤 수 있음."""
import asyncio
import json
from contextlib import asynccontextmanager


class Engine:
    def __init__(self) -> None:
        self.port = 0
        self.status = 200
        self.silent = False  # 붙기는 되고 답이 없음
        self.asked: list[tuple[str, str, dict[str, str]]] = []  # (메서드, 경로, 머리)
        self.answers: dict[str, object] = {}  # 경로 → 답의 본문(JSON)
        self._server = None
        self._open: set[asyncio.StreamWriter] = set()

    def url(self, path: str = "") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def paths(self) -> set[str]:
        return {path for _, path, _ in self.asked}

    async def on(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def off(self) -> None:
        self._server.close()
        for writer in list(self._open):
            writer.transport.abort()
        await self._server.wait_closed()

    async def _serve(self, reader, writer) -> None:
        self._open.add(writer)
        try:
            while line := await reader.readline():
                method, path, _ = line.decode().split(" ", 2)
                headers = {}
                while (raw := (await reader.readline()).decode().strip()):
                    name, _, value = raw.partition(":")
                    headers[name.lower()] = value.strip()
                await reader.readexactly(int(headers.get("content-length", 0)))
                self.asked.append((method, path, headers))
                if self.silent:
                    await asyncio.sleep(3600)
                body = json.dumps(self.answers.get(path, {"data": []})).encode()
                writer.write(f"HTTP/1.1 {self.status} X\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._open.discard(writer)
            writer.close()


@asynccontextmanager
async def engines(count: int = 1):
    made = [Engine() for _ in range(count)]
    for engine in made:
        await engine.on()
    try:
        yield made
    finally:
        for engine in made:
            await engine.off()


async def until(true, limit_s: float = 5.0) -> None:
    async with asyncio.timeout(limit_s):
        while not true():
            await asyncio.sleep(0.005)


@asynccontextmanager
async def watched(states):
    """앱처럼 확인을 뒤에서 돌리고, 끝날 때 취소하고 기다림."""
    tasks = states.start()
    try:
        yield states
    finally:
        for task in tasks:
            task.cancel()
        async with asyncio.timeout(2):
            await asyncio.gather(*tasks, return_exceptions=True)


async def ask_now(state) -> bool:
    """뒤에서 도는 확인 없이 지금 한 번 물음."""
    for probe in state.probes:
        await probe.look()
    return state.alive
