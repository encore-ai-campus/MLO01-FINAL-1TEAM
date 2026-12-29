"""DB 가 죽은 동안의 두 앱: 상태 주소의 답과, 나머지 요청을 입구에서 바로 `503` 으로 끝내기(멈춘 DB 를 기다리지 않게)."""
import logging
from collections.abc import Callable, Sequence

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from rag_shared import metrics
from rag_shared.errors import UNAVAILABLE_MESSAGE, error_response
from rag_shared.server_state import ServerStates

log = logging.getLogger(__name__)
DB = "db"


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
        trace = self.trace_id(Request(scope))
        log.error("DB 가 죽어 있어 받지 않음", extra={"event": "request.error", "trace_id": trace, "code": "SERVICE_UNAVAILABLE"})
        await error_response(503, {"code": "SERVICE_UNAVAILABLE", "message": UNAVAILABLE_MESSAGE, "trace_id": trace})(scope, receive, send)

    def _may_enter(self, scope: Scope) -> bool:
        states: ServerStates | None = getattr(scope["app"].state, "servers", None)
        if states is None or states.alive(DB):
            return True
        return scope["path"].removeprefix(scope.get("root_path", "")) in self.open
