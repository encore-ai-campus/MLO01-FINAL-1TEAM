"""운영 로그: 표준 출력에 JSON 한 줄(architecture.md 7.4, 백엔드 결정 2026-12-01).

기술 진단만 남깁니다(예외 · 지연 · 대체 이유 · 이벤트 로그 쓰기 실패). 누가 무엇을 했나는 이벤트 로그(`auth_audit_log`) 하나에만 쓰고,
여기서는 `trace_id` 로 가리킵니다. 사용자 ID · 질의 원문 · 본문 · 토큰은 넣지 않습니다.
요청 · 작업의 `trace_id` 는 `current_trace` 로 저절로 붙고, 부르는 쪽이 준 값이 있으면 그것을 씁니다.
부르는 곳은 `log.warning("…", extra={"event": "qa.fallback", "trace_id": …, "code": …})` 처럼 공통 필드를 `extra` 로 줍니다.
"""
import json
import logging
import re
import sys
import traceback
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from rag_shared.current_version import KST

FIELDS = ("event", "trace_id", "raw_id", "duration_ms", "code", "api_path", "subject_kind", "reset_at",
          "key", "version", "action", "format")  # 설정 키 · 판, 감사 액션 이름, 올린 파일의 형식(기술 진단, 사람 값 아님)

# 지금 처리하는 요청이나 작업의 번호. asyncio 작업과 `to_thread` 는 만들 때의 값을 가져가므로 응답 뒤에 도는 일도 그 요청의 번호
current_trace: ContextVar[str | None] = ContextVar("current_trace", default=None)
# 웹 서버의 접근 로그와 잇는 번호(로그 설계 v0.4 151줄). 우리 번호(`trace_id`)를 대신하지 않음: 바깥이 준 값은 감사 · 답변 기록의 열쇠가 되지 못함
_proxy_request: ContextVar[str | None] = ContextVar("proxy_request", default=None)
_PROXY_ID = re.compile(rb"(web-)?[0-9a-f]{32}")  # nginx 의 `$request_id`, 웹 앱이 붙이는 번호


def _proxy_id(scope: Scope) -> str | None:
    """`X-Request-Id`. 정한 꼴과 꼭 맞는 것 하나일 때만: 로그에 남의 글을 심지 못하게."""
    sent = [value for name, value in scope["headers"] if name == b"x-request-id"]
    return sent[0].decode() if len(sent) == 1 and _PROXY_ID.fullmatch(sent[0]) else None


class TraceLogs:
    """요청이 도는 동안의 로그에 그 요청의 번호를 붙임. `trace_id` 는 앱마다 접두사가 다른 함수로, 응답 · 감사와 같은 값을 줌."""

    def __init__(self, app: ASGIApp, trace_id: Callable[[Request], str]) -> None:
        self.app, self.trace_id = app, trace_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        trace, proxy = current_trace.set(self.trace_id(Request(scope))), _proxy_request.set(_proxy_id(scope))
        try:
            await self.app(scope, receive, send)
        finally:
            current_trace.reset(trace)
            _proxy_request.reset(proxy)


# 바로 뒤에 사용자 번호가 오는 주소. 접근 로그에서 그 번호를 가림(14차 44줄). 문서 · 신고 · 작업의 번호는 사람이 아니라 그대로 둠.
# 번호의 꼴만 봄(`/applications/status` 는 남음). 서버는 `-` 없는 것, `{…}` 와 `urn:uuid:` 를 붙인 것도 같은 번호로 받음
USER_ID_FOLLOWS = ("/admin/v1/accounts/", "/api/v1/auth/applications/")
_USER_ID = re.compile(f"({'|'.join(map(re.escape, USER_ID_FOLLOWS))})[^/]*?(?:[0-9a-fA-F]-?){{32}}[^/]*")


class JsonFormatter(logging.Formatter):
    def __init__(self, app: str) -> None:
        super().__init__()
        self.app = app

    def format(self, record: logging.LogRecord) -> str:
        # ts 는 한국 시간 +09:00(서비스 시간대 Asia/Seoul 하나, architecture.md 운영 로그)
        out = {"ts": datetime.fromtimestamp(record.created, KST).isoformat(), "level": record.levelname.lower(),
               "app": self.app, "logger": record.name, "msg": record.getMessage()}
        out |= {k: getattr(record, k) for k in FIELDS if hasattr(record, k)}
        if out.get("trace_id") is None and (trace := current_trace.get()) is not None:
            out["trace_id"] = trace
        if (proxy := _proxy_request.get()) is not None:
            out["proxy_request_id"] = proxy
        if record.exc_info and record.exc_info[1] is not None:
            # 예외 종류와 위치만. 예외 글에는 값(DB 행 · 본문 조각)이 들 수 있어 넣지 않음(pipeline.md §4.9)
            exc = record.exc_info[1]
            frames = traceback.extract_tb(exc.__traceback__)
            out["exc"] = {"type": type(exc).__name__, "at": [f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno} {f.name}" for f in frames]}
        return json.dumps(out, ensure_ascii=False, default=str)


def _without_person(record: logging.LogRecord) -> bool:
    """uvicorn 접근 로그의 주소에서 `?` 뒤를 빼고 사용자 번호를 가림: GET 경로의 검색어와 누구의 일인지가 남지 않게. 인자는 (주소, 메서드, 경로, HTTP 판, 상태)."""
    if isinstance(record.args, tuple) and len(record.args) == 5:
        client, method, path, *rest = record.args
        record.args = (client, method, _USER_ID.sub(r"\1{user_id}", str(path).partition("?")[0]), *rest)
    return True


def setup(app: str, level: int = logging.INFO) -> None:
    """앱이 시작할 때(lifespan). 루트 로거에 JSON 한 줄 출력을 하나 붙임(다시 불러도 하나). uvicorn 자체 로거는 검색어와 사용자 번호를 빼는 것 말고는 건드리지 않음."""
    logging.getLogger("uvicorn.access").addFilter(_without_person)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # 요청마다 주소를 한 줄씩 남김: 서버 상태를 몇 초마다 묻는 것까지 쌓임
    root = logging.getLogger()
    if any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(app))
    root.addHandler(handler)
    root.setLevel(level)
