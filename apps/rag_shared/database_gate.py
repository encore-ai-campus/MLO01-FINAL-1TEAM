"""DB 가 살아 있는지 묻는 법과, 죽은 동안의 두 앱: 상태 주소의 답, 나머지 요청을 입구에서 바로 `503` 으로 끝내기(멈춘 DB 를 기다리지 않게)."""
import logging
from collections.abc import Callable, Mapping, Sequence

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from rag_shared import metrics
from rag_shared.errors import UNAVAILABLE_MESSAGE, error_response
from rag_shared.server_state import Probe, ServerStates

log = logging.getLogger(__name__)
DB = "db"


class DatabaseCheck:
    """요청이 쓰는 풀이 아니라 붙어 있는 연결 하나로 물음: 풀이 가득 찬 것은 DB 가 죽은 것이 아님. 답하지 않은 연결은 버려 바로 뒤의
    두 번째는 새 연결로 묻고, 쉬는 동안 상대가 끊으면 바로 물음."""

    def __init__(self, dsn: str, settings: Mapping[str, str]) -> None:
        self._dsn, self._settings = dsn, settings
        self._conn: asyncpg.Connection | None = None
        self.probe = Probe(self, self.close)

    async def __call__(self) -> None:
        conn, self._conn = self._conn, None
        try:
            conn = conn or await self._open()
            await conn.fetchval("SELECT 1")
        except asyncpg.TooManyConnectionsError:  # 자리가 없다고 DB 가 답한 것
            return
        except BaseException:
            if conn is not None:
                conn.terminate()  # 멈춘 서버는 close() 에도 답하지 않음
            raise
        self._conn = conn

    async def _open(self) -> asyncpg.Connection:
        conn = await asyncpg.connect(self._dsn, server_settings=self._settings)
        conn.add_termination_listener(self._ended)
        return conn

    def _ended(self, conn) -> None:
        """연결이 끝날 때마다 불림(우리가 닫은 때도). 우리가 닫는 것은 먼저 손에서 놓은 뒤라 여기 있는 것은 상대가 끊은 것."""
        if conn is self._conn:
            self._conn = None
            self.probe.hurry()

    async def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.terminate()


def install_health(app: FastAPI, path: str, names: Sequence[str]) -> None:
    """`names` 가 모두 살아 있으면 `200`. 메모리의 상태만 읽으므로 로그인 없이 몇 번을 불러도 서버에 묻지 않음."""
    @app.get(path, include_in_schema=False)
    async def health() -> JSONResponse:
        states = getattr(app.state, "servers", None)  # 앱이 뜨기 전에는 없음
        dead = [DB] if states is None else [name for name in names if not states.alive(name)]
        body = {"status": "unavailable", "reason": dead} if dead else {"status": "ok"}
        return JSONResponse(body, 503 if dead else 200, headers={"Cache-Control": "no-store"})


class RefuseWithoutDatabase:
    def __init__(self, app: ASGIApp, health_path: str, trace_id: Callable[[Request], str]) -> None:
        self.app, self.open, self.trace_id = app, (health_path, metrics.PATH), trace_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._may_enter(scope):
            return await self.app(scope, receive, send)
        request = Request(scope)
        trace = self.trace_id(request)
        if metrics.CHECK not in request.headers:  # 상대 앱이 몇 초마다 묻는 것에 사람의 요청이 막힌 줄이 묻히지 않게
            log.error("DB 가 죽어 있어 받지 않음", extra={"event": "request.error", "trace_id": trace, "code": "SERVICE_UNAVAILABLE"})
        await error_response(503, {"code": "SERVICE_UNAVAILABLE", "message": UNAVAILABLE_MESSAGE, "trace_id": trace})(scope, receive, send)

    def _may_enter(self, scope: Scope) -> bool:
        states: ServerStates | None = getattr(scope["app"].state, "servers", None)
        if states is None or states.alive(DB):
            return True
        return scope["path"].removeprefix(scope.get("root_path", "")) in self.open
