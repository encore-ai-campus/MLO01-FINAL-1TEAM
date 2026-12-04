"""공통 오류 모양(약속서 00 4절)과 오류 처리기. 서버와 파이프라인 앱이 같은 `{"error": {...}}` 본문을 냄."""
import logging
from collections.abc import Callable

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

log = logging.getLogger(__name__)
# DB 에 연결하지 못함 → 503(약속서 00 4.3). SQL 오류 등은 500. 풀이 다 차면 시간 제한 없이 기다리고,
# TimeoutError 는 새 연결을 맺을 때(DB_CONNECT_TIMEOUT_S)만 나며 OSError 하위라 여기서 잡힘.
# 그래서 다른 시간 초과(LLM 등)를 그 자리에서 잡지 않고 올리면 503 이 됨 — 그런 곳은 직접 잡을 것
DB_UNAVAILABLE = (OSError, asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError, asyncpg.TooManyConnectionsError)


class ApiError(Exception):
    """기능이 내는 4xx. 앱의 처리기가 `{"error": {...}}` 본문으로 바꿈. `extra` 는 `error` 에 더할 필드(원문 403 의 소관 부서 안내, 약속서 00 4.2)."""

    def __init__(self, http_status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(code)
        self.http_status, self.code, self.message, self.extra = http_status, code, message, extra or {}


def install_error_handlers(app: FastAPI, trace_id: Callable[[Request], str]) -> None:
    """앱이 내는 4xx·5xx 를 모두 `{"error": {"code", "message", "trace_id"}}` 로(약속서 00 4절). `trace_id` 는 앱마다 접두사가 다름."""

    def _error(request: Request, http_status: int, code: str, message: str, headers=None, extra: dict | None = None) -> JSONResponse:
        headers = {**(headers or {}), "Cache-Control": "no-store"}  # 모든 오류 응답: 요청자마다 다른 판정(원문 403·404 등)이 공유 캐시에 남지 않게
        if http_status == 401:  # 모든 401 에(RFC 9110 15.5.2, 약속서 00 4.2). 본문은 그대로
            headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse({"error": {"code": code, "message": message, "trace_id": trace_id(request), **(extra or {})}},
                            status_code=http_status, headers=headers)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return _error(request, exc.http_status, exc.code, exc.message, extra=exc.extra)

    @app.exception_handler(RequestValidationError)
    async def validation_failed(request: Request, exc: RequestValidationError):
        # 위치와 이유만. 입력값은 넣지 않음
        message = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        return _error(request, 422, "VALIDATION_FAILED", message)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):  # 없는 주소(404)·맞지 않는 메서드(405) 등
        code = "NOT_FOUND" if exc.status_code == 404 else "VALIDATION_FAILED" if exc.status_code < 500 else "INTERNAL_ERROR"
        return _error(request, exc.status_code, code, str(exc.detail), exc.headers)  # 405 의 Allow 등

    async def db_unavailable(request: Request, exc: Exception):
        log.error("DB 에 연결하지 못함", exc_info=exc,
                  extra={"event": "request.error", "trace_id": trace_id(request), "code": "SERVICE_UNAVAILABLE"})
        return _error(request, 503, "SERVICE_UNAVAILABLE", "잠시 뒤 다시 시도해 주세요.")

    for exc_type in DB_UNAVAILABLE:
        app.add_exception_handler(exc_type, db_unavailable)

    @app.exception_handler(asyncpg.PostgresError)
    async def db_error(request: Request, exc: asyncpg.PostgresError):
        # 클래스·sqlstate·제약 이름만. asyncpg 오류 글의 DETAIL 에는 실패한 행 전체(이메일·해시 등)가 들어 있음.
        # 연결 장애(DB_UNAVAILABLE)는 더 구체적인 위 처리기가 먼저 받음
        log.error("처리하지 못한 DB 오류 %s sqlstate=%s constraint=%s", type(exc).__name__, getattr(exc, "sqlstate", None),
                  getattr(exc, "constraint_name", None), extra={"event": "request.error", "trace_id": trace_id(request),
                                                                "code": getattr(exc, "sqlstate", None)})
        return _error(request, 500, "INTERNAL_ERROR", "서버 오류입니다. trace_id 와 함께 문의해 주세요.")

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        log.error("처리하지 못한 오류", exc_info=exc,
                  extra={"event": "request.error", "trace_id": trace_id(request), "code": type(exc).__name__})
        return _error(request, 500, "INTERNAL_ERROR", "서버 오류입니다. trace_id 와 함께 문의해 주세요.")
