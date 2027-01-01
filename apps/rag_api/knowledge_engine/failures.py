"""찾기 채널의 고장: 어댑터가 DB 오류를 가르는 자리(`index_failure`)와 엔진이 채널 하나를 읽고 고장을 알리는 자리(`attempt`)."""
import logging
from collections.abc import Awaitable
from contextlib import asynccontextmanager

import asyncpg

from rag_api.knowledge_engine.ports import IndexUnavailable
from rag_shared import metrics
from rag_shared.errors import DB_UNAVAILABLE

log = logging.getLogger(__name__)
# 색인이 아니라 우리 SQL · 권한 · 값의 잘못과, 되돌리지 않은 트랜잭션을 이어 쓴 것(25). 폴백으로 가리면 고칠 것이 안 보이므로 그대로 500
_OUR_FAULT = (asyncpg.PostgresSyntaxError, asyncpg.UndefinedColumnError, asyncpg.UndefinedParameterError, asyncpg.DatatypeMismatchError,
              asyncpg.InsufficientPrivilegeError, asyncpg.DataError, asyncpg.InvalidTransactionStateError,
              asyncpg.InvalidAuthorizationSpecificationError, asyncpg.InvalidPasswordError)


@asynccontextmanager
async def index_failure(what: str):
    """키워드 · 벡터 · PG 그래프의 읽기를 감쌈(함수 위에 붙임): 남은 채널로 답할 수 있는 고장만 `IndexUnavailable` 로.
    확장이 내는 코드를 우리가 정하지 못하므로 고장이 아닌 것을 적음. 답이 줄어드는 자리라 법령(참고 칸) · AGE(PG 가 같은 답을 냄)보다 좁게 잡음.
    트랜잭션을 여는 `async with` 바깥에 두어야 되돌리고 연결을 돌려준 뒤에 폴백함."""
    try:
        yield
    except (*DB_UNAVAILABLE, *_OUR_FAULT):
        raise
    except asyncpg.PostgresError as exc:
        raise IndexUnavailable(what) from exc


async def attempt[T](call: Awaitable[T], what: str, reason: str, *, event: str = "search.fallback") -> T | None:
    """채널 하나를 읽음. 고장이면 로그와 지표를 남기고 None: 부르는 쪽이 남은 채널로 답함. 예외 글에는 값이 들 수 있어 종류만 남김(logs.py)."""
    try:
        return await call
    except IndexUnavailable as e:
        code = type(e.__cause__ or e).__name__
        log.warning("%s: %s", what, code, extra={"event": event, "code": code})
        metrics.search_fallback(reason)
        return None
