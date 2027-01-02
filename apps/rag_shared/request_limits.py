"""요청 한도(`system_setting('request_limits')`)를 검사하는 순간의 값으로 봄(APP · PIPE · MCP 공용).

요청 모델은 앱이 뜰 때 만들어지므로 숫자를 박지 않고, 이 요청이 고정한 설정 판의 값을 `ContextVar` 로 넘긴다
(FastAPI 가 본문 검증에 값을 넘길 자리를 주지 않음). 오류의 종류 · 글 · 순서는 pydantic 의 `max_length` · `le` 와 같다.
"""
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Annotated, Any

from fastapi import Request
from pydantic import Field
from pydantic_core import PydanticKnownError, core_schema
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from rag_shared.policy_settings import DEFAULTS, request_policy
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy

_limits: ContextVar[RequestLimitsPolicy] = ContextVar("request_limits")


@contextmanager
def limits_scope(policy: RequestLimitsPolicy) -> Iterator[None]:
    token = _limits.set(policy)
    try:
        yield
    finally:
        _limits.reset(token)


def current_limits() -> RequestLimitsPolicy:
    """지금 요청의 한도. 요청 모델의 검증 안에서만 씀: 범위 밖에서는 아무 표시 없이 기본값이라, 서비스 코드는 라우트가
    `request_policy(request, "request_limits")` 로 읽은 값을 인자로 받는다."""
    return _limits.get(DEFAULTS["request_limits"])


class RequestLimitsMiddleware:
    """요청 처음에 설정 판을 고정하고 그 판의 한도를 끝까지 씀. 스냅샷이 아직 없으면 기본값.
    본문 크기도 그 판의 값으로 받는 도중에 끊음(413): `own_size` 에 적힌 경로로의 POST 는 그 설정의 칸(설정 키, 칸), 나머지는 `max_body_bytes`."""

    def __init__(self, app: ASGIApp, own_size: Mapping[str, tuple[str, str]]) -> None:
        self.app, self.own_size = app, own_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limits = request_policy(Request(scope), "request_limits")
        path = scope["path"].removeprefix(scope.get("root_path", ""))
        own = self.own_size.get(path) if scope["method"] == "POST" else None
        size = getattr(request_policy(Request(scope), own[0]), own[1]) if own else limits.max_body_bytes
        with limits_scope(limits):
            await RequestBodyLimitMiddleware(self.app, size)(scope, receive, send)


class _Check:
    """`Annotated` 에 다는 검사 하나. 숫자는 Swagger 에 고정하지 않고 기본값만 설명 글로 보임."""

    def __init__(self, name: str) -> None:
        self.name, self.default = name, getattr(DEFAULTS["request_limits"], name)  # 틀린 이름은 앱이 뜰 때 드러남

    @property
    def limit(self) -> int:
        return getattr(current_limits(), self.name)

    def __get_pydantic_json_schema__(self, schema, handler) -> dict:
        return {**handler(schema), "description": f"{self.describe()}, 회사 설정에 따라 다름"}


class MaxChars(_Check):
    """글자 수 상한. 앞뒤 공백 지움 · 하한 → 길이 → 글 모양(`PgText` 의 NUL) 순서."""

    def describe(self) -> str:
        return f"기본 {self.default}자"

    def check(self, value: str) -> str:
        if len(value) > (limit := self.limit):
            raise PydanticKnownError("string_too_long", {"max_length": limit})
        return value

    def __get_pydantic_core_schema__(self, source, handler) -> core_schema.CoreSchema:
        text = {"min_length": 0, **handler(source)}  # 하한이 있으면 pydantic 이 짝 없는 서로게이트를 길이보다 먼저 거부함(숫자를 박았을 때와 같음)
        pattern = core_schema.str_schema(pattern=text.pop("pattern"))
        return core_schema.chain_schema([core_schema.no_info_after_validator_function(self.check, text), pattern])

    def __get_pydantic_json_schema__(self, schema, handler) -> dict:
        shown = super().__get_pydantic_json_schema__(schema, handler)
        while schema["type"] != "chain":  # 뒤에 단 BeforeValidator 등이 감쌈
            schema = schema["schema"]
        if shown.get("minLength") == 0:
            del shown["minLength"]
        return {**shown, "pattern": schema["steps"][1]["pattern"]}


class MaxItems(_Check):
    """목록 개수 상한. 항목보다 먼저 봄."""

    def describe(self) -> str:
        return f"기본 {self.default}개"

    def check(self, value: object) -> object:
        if isinstance(value, (list, tuple)) and len(value) > (limit := self.limit):
            raise PydanticKnownError("too_long", {"field_type": "List", "max_length": limit, "actual_length": len(value)})
        return value

    def __get_pydantic_core_schema__(self, source, handler) -> core_schema.CoreSchema:
        return core_schema.no_info_before_validator_function(self.check, handler(source))


class AtMost(_Check):
    """쪽 크기 상한(`<이름>_max`). 짝인 `<이름>_default` 와 함께 `page_size` 로만 씀."""

    def describe(self) -> str:
        page = getattr(DEFAULTS["request_limits"], self.name.removesuffix("_max") + "_default")
        return f"안 보내면 {page}, 상한 {self.default}(기본)"

    def check(self, value: int) -> int:
        if value > (limit := self.limit):
            raise PydanticKnownError("less_than_equal", {"le": limit})
        return value

    def __get_pydantic_core_schema__(self, source, handler) -> core_schema.CoreSchema:
        return core_schema.no_info_after_validator_function(self.check, handler(source))


def page_size(name: str, kind: Any = int) -> Any:
    """쪽 크기 한 칸의 타입: 안 보내면 그 순간의 `<name>_default`, 상한 `<name>_max`."""
    return Annotated[kind, Field(ge=1, default_factory=lambda: getattr(current_limits(), f"{name}_default")), AtMost(f"{name}_max")]
