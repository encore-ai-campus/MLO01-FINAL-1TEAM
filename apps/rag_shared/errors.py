"""공통 오류 모양(약속서 00 4절)과 오류 처리기. 서버와 파이프라인 앱이 같은 `{"error": {...}}` 본문을 냄."""
import logging
from collections.abc import Callable
from typing import Literal

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException

log = logging.getLogger(__name__)
# DB 에 연결하지 못함 → 503(약속서 00 4.3). SQL 오류 등은 500. 풀이 다 차면 시간 제한 없이 기다리고,
# TimeoutError 는 새 연결을 맺을 때(DB_CONNECT_TIMEOUT_S)만 나며 OSError 하위라 여기서 잡힘.
# 그래서 다른 시간 초과(LLM 등)를 그 자리에서 잡지 않고 올리면 503 이 됨 — 그런 곳은 직접 잡을 것
DB_UNAVAILABLE = (OSError, asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError, asyncpg.TooManyConnectionsError,
                  asyncpg.AdminShutdownError, asyncpg.CrashShutdownError)  # 뒤의 둘은 DB 가 내려가며 끊은 연결
# 회사 규칙이 막은 403 의 글. 무엇이 모자란지는 규칙이 여럿이라 하나로 말할 수 없음
NOT_ALLOWED = "이 일을 할 권한이 없습니다."
UNAVAILABLE_MESSAGE = "잠시 뒤 다시 시도해 주세요."


class ErrorDetail(BaseModel):
    """오류 본문의 `error`(약속서 00 4.2). API 에 따라 필드가 더해짐(원문 403 의 소관 부서 안내, 적재 API 의 `issues` 등)."""
    model_config = ConfigDict(extra="allow")
    code: str
    message: str
    trace_id: str


class ErrorBody(BaseModel):
    error: ErrorDetail


class ClosedDetail(ErrorDetail):
    code: Literal["ACCOUNT_INACTIVE", "ACCOUNT_EXPIRED"]


class AccountClosed(BaseModel):
    """계정 상태로 막힌 403. 같은 상태에 다른 본문 모양이 있는 경로만 따로 적음."""
    error: ClosedDetail


# 공통 오류의 설명(약속서 00 4.2 · 4.3 문구를 짧게). 경로는 `error_responses` 에 자기 문구만 덮어씀
COMMON_ERRORS = {
    401: "UNAUTHENTICATED: 로그인이 필요한 기능에 세션이 없음, 또는 세션이 만료됨",
    413: "본문이 너무 큼. 받는 도중에 끊으므로 본문 모양이 다를 수 있음",
    422: "VALIDATION_FAILED: 입력 형식이 틀림",
    429: "RATE_LIMITED: 분당 또는 일일 호출 한도를 넘음",
    500: "INTERNAL_ERROR: 예상하지 못한 서버 오류",
    503: "SERVICE_UNAVAILABLE: DB 장애 등으로 대체 동작으로도 답할 수 없음",
}


# 계정 상태 때문에 막히는 403 의 설명. 비로그인도 쓰는 경로는 뒤의 것만(승인 전 · 거절된 계정은 공개 문서를 봄)
CLOSED_403 = "ACCOUNT_INACTIVE: 막힌 계정 · ACCOUNT_EXPIRED: 이용 종료일이 지난 계정"
ACCOUNT_403 = "ACCOUNT_PENDING: 승인 전 계정 · ACCOUNT_REJECTED: 거절된 계정 · " + CLOSED_403


def error_responses(codes: dict[int, str | tuple[str, type[BaseModel]] | None]) -> dict[int, dict]:
    """라우트 `responses=` 용 오류 응답 문서(Swagger). 값이 None 이면 COMMON_ERRORS 문구, 문자열이면 그 문구,
    (문구, 모델)이면 본문 모델도 바꿈. 본문은 공통 오류 모양(ErrorBody). 413 은 Content-Length 로 미리 끊으면 서버 기본 글
    (text/plain), 청크 전송을 받다가 끊으면 공통 오류 모양(code 는 VALIDATION_FAILED)이라 둘 다 적음."""
    out = {}
    for status, spec in codes.items():
        desc, model = spec if isinstance(spec, tuple) else (spec or COMMON_ERRORS[status], ErrorBody)
        out[status] = {"description": desc, "model": model}
        if status == 401:  # RFC 9110 15.5.2(약속서 00 4.2)
            out[401]["headers"] = {"WWW-Authenticate": {"description": "Bearer", "schema": {"type": "string"}}}
        if status == 429:
            out[429]["headers"] = {"Retry-After": {"description": "걸린 한도가 모두 풀릴 때까지 남은 초",
                                                  "schema": {"type": "integer", "minimum": 1}}}
        if status == 413:
            out[413]["content"] = {"text/plain": {"schema": {"type": "string"}}}
    return out


class ApiError(Exception):
    """기능이 내는 4xx. 앱의 처리기가 `{"error": {...}}` 본문으로 바꿈. `extra` 는 `error` 에 더할 필드(원문 403 의 소관 부서 안내, 약속서 00 4.2)."""

    def __init__(self, http_status: int, code: str, message: str, extra: dict | None = None,
                 *, headers: dict[str, str] | None = None):
        super().__init__(code)
        self.http_status, self.code, self.message, self.extra = http_status, code, message, extra or {}
        self.headers = headers


def validation_message(exc: RequestValidationError) -> str:
    """요청 검증 422 의 글. 위치와 이유만, 입력값은 넣지 않음."""
    return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())


class CheckFailed(Exception):
    """검사에 막혀 내는 5xx 의 원인(`raise ApiError(503, …) from CheckFailed("…")`). 글은 값 없는 고정 문구라 처리기가 로그 글에 씀.
    다른 원인 예외의 글은 값이 들 수 있어 로그에 넣지 않음(logs.py)."""


def error_response(http_status: int, code: str, message: str, trace_id: str, *, headers=None, extra: dict | None = None) -> JSONResponse:
    headers = {**(headers or {}), "Cache-Control": "no-store"}  # 모든 오류 응답: 요청자마다 다른 판정(원문 403·404 등)이 공유 캐시에 남지 않게
    if http_status == 401:  # 모든 401 에(RFC 9110 15.5.2, 약속서 00 4.2). 본문은 그대로
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse({"error": {"code": code, "message": message, "trace_id": trace_id, **(extra or {})}},
                        status_code=http_status, headers=headers)


def install_error_handlers(app: FastAPI, trace_id: Callable[[Request], str], *,
                           on_error: Callable[[Request, int, list[str]], None] | None = None) -> None:
    """앱이 내는 4xx·5xx 를 모두 `{"error": {"code", "message", "trace_id"}}` 로(약속서 00 4절). `trace_id` 는 앱마다 접두사가 다름.
    `on_error` 는 오류를 낼 때마다 (요청, 상태, 오류 코드 목록)으로 부름. 무엇을 할지는 앱이 정함."""

    def _error(request: Request, http_status: int, code: str, message: str, headers=None, extra: dict | None = None) -> JSONResponse:
        if on_error is not None:
            on_error(request, http_status, (extra or {}).get("issues") or [code])
        return error_response(http_status, code, message, trace_id(request), headers=headers, extra=extra)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        if exc.http_status >= 500 and (cause := exc.__cause__) is not None:  # 원인이 있는 5xx(인증 제공자 장애 등): 응답과 같은 trace_id 로
            log.error("요청을 처리하지 못함%s", f": {cause}" if isinstance(cause, CheckFailed) else "", exc_info=cause,
                      extra={"event": "request.error", "trace_id": trace_id(request), "code": type(cause).__name__})
        return _error(request, exc.http_status, exc.code, exc.message, headers=exc.headers, extra=exc.extra)

    @app.exception_handler(RequestValidationError)
    async def validation_failed(request: Request, exc: RequestValidationError):
        return _error(request, 422, "VALIDATION_FAILED", validation_message(exc))

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):  # 없는 주소(404)·맞지 않는 메서드(405)·인증 모듈의 401 등
        # 401 은 인증 모듈(FastAPI HTTPBearer 등)이 내는 거절: 화면이 로그인으로 보내는 code(공통 명세 4절)
        code = ("UNAUTHENTICATED" if exc.status_code == 401 else "NOT_FOUND" if exc.status_code == 404
                else "VALIDATION_FAILED" if exc.status_code < 500 else "INTERNAL_ERROR")
        return _error(request, exc.status_code, code, str(exc.detail), exc.headers)  # 405 의 Allow 등

    async def db_unavailable(request: Request, exc: Exception):
        log.error("DB 에 연결하지 못함", exc_info=exc,
                  extra={"event": "request.error", "trace_id": trace_id(request), "code": "SERVICE_UNAVAILABLE"})
        return _error(request, 503, "SERVICE_UNAVAILABLE", UNAVAILABLE_MESSAGE)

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
