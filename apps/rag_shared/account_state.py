"""계정의 지금 상태를 묻는 말, 그리고 끝난 계정의 요청을 막는 문(23차 64 ~ 75줄, 18차 68 · 69줄).

비슷해 보이지만 다른 물음이라 나눠 두고, 묻는 자리는 모두 여기 것을 부른다. 인자 `u` 는 `user_account` 의 별칭.

- `approved`: 고칠 수 있는 계정인지. 종료일은 안 봄: 종료일이 막 지난 사람도 새벽 작업이 끄기 전에는 연장할 수 있어야 함
- `deactivated`: 꺼진 계정인지. 되살릴 수 있는 것
- `usable`: 지금 쓸 수 있는 사람인지. 종료일은 그날 23:59:59(한국 시각)까지이고 다음 날 00:00 부터 지난 것
- `staying`: 종료일 없이 남는 사람인지
- `kept_grant` · `granted_depts`: 살아 있는 한시 열람의 줄, 지금 한시로 열려 있는 다른 부서(23차 105 ~ 117줄)
- `refuse_closed`: 이 요청을 막을지. 승인 전 · 거절된 계정은 공개 문서를 볼 수 있어 보지 않음(22차 43줄)
"""
import asyncio
from collections.abc import Collection
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID

from starlette.requests import Request

from rag_shared import audit
from rag_shared.errors import ApiError

if TYPE_CHECKING:
    from rag_shared.auth_context import AuthContext

DEFAULT_TIMEOUT_S = 5.0  # 앱이 `app.state.account_timeout_s` 를 두지 않았을 때(시험)
ACCOUNT_LOCK = "account-roles"  # 계정 변경(역할 · 종료일 · 되살리기)과 퇴사자 폐기가 한 줄로 서는 잠금
OFFBOARDING_USER_LOCK_CLASS = 2  # (2, hashtext(user_id)): 외부 저장소 삭제와 계정 되살리기의 순서를 맞춤
# 트랜잭션이 잠금을 기다리다 자정을 넘길 수 있어 문장이 시작한 때로. DB 연결의 시간대와 상관없음
_TODAY = "(statement_timestamp() AT TIME ZONE 'Asia/Seoul')::date"
# 막힌 요청의 답
CLOSED = {"ACCOUNT_INACTIVE": "중지된 계정입니다.", "ACCOUNT_EXPIRED": "이용 기간이 끝난 계정입니다. 계속 써야 하면 관리자에게 연장을 요청해 주세요."}


async def lock_accounts(conn) -> None:
    """트랜잭션이 끝날 때까지. 계정 변경과 퇴사자 폐기의 쓰기가 서로 엇갈리지 않게 함."""
    await conn.execute("SELECT pg_advisory_xact_lock(1, hashtext($1))", ACCOUNT_LOCK)


async def lock_login_user(conn, user_id: UUID) -> None:
    """로그인 · 비밀번호 변경과 계정 행 잠금 순서를 맞춤."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"upmutok-login-user:{user_id}")


async def lock_auto_classify(conn) -> None:
    """`auto_classify.hold_dept` 저장 · 부서 비활성화 · 부서 권한 부여를 직렬화하는 트랜잭션 자문 잠금."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('setting:auto_classify', 0))")


async def try_lock_offboarding_user_xact(conn, user_id: UUID) -> bool:
    """되살리기 트랜잭션 안에서 호출: 해당 계정의 외부 저장소 삭제가 진행 중이면 False(기다리지 않아 교착 없음)."""
    return bool(await conn.fetchval("SELECT pg_try_advisory_xact_lock($1, hashtext($2))", OFFBOARDING_USER_LOCK_CLASS, str(user_id)))


async def _wait_uninterruptible(awaitable) -> tuple[asyncio.Future, asyncio.CancelledError | None]:
    fut = asyncio.ensure_future(awaitable)
    cancelled = None
    while not fut.done():
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception:
            break
    return fut, cancelled


async def run_to_finish(fn, *args):
    """이미 시작한 스레드 작업이 끝날 때까지 기다림(취소가 와도 스레드가 끝난 뒤 취소를 올림)."""
    fut, cancelled = await _wait_uninterruptible(asyncio.to_thread(fn, *args))
    if cancelled is not None:
        if not fut.cancelled():
            fut.exception()
        raise cancelled
    return fut.result()


async def _unlock_all(conn, held: list[str]) -> None:
    if getattr(conn, "is_closed", lambda: False)():
        return
    cancelled = None
    for key in reversed(held):
        fut, exc = await _wait_uninterruptible(conn.execute("SELECT pg_advisory_unlock($1, hashtext($2))", OFFBOARDING_USER_LOCK_CLASS, key))
        if not fut.cancelled():
            fut.exception()
        cancelled = cancelled or exc
    if cancelled is not None:
        raise cancelled


@asynccontextmanager
async def lock_offboarding_users(conn, users: Collection[UUID]):
    """외부 저장소 삭제 구간 동안 계정별 세션 자문 잠금을 쥠. 이름 순으로 잡아 다중 계정 교착을 막음."""
    keys = sorted({str(user) for user in users})
    held: list[str] = []
    try:
        for key in keys:
            await conn.execute("SELECT pg_advisory_lock($1, hashtext($2))", OFFBOARDING_USER_LOCK_CLASS, key)
            held.append(key)
        yield
    finally:
        await _unlock_all(conn, held)


_LOCK_STATUS_SQL = """
SELECT has_schema_privilege(n.oid, 'USAGE') AND has_table_privilege(c.oid, 'SELECT')
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'upmutok_accounts' AND c.relname = 'account_lock'
"""
_LOCKED_USERS_SQL = "SELECT user_id FROM upmutok_accounts.account_lock WHERE user_id = ANY($1::uuid[])"


class LockCheck(NamedTuple):
    """선택형 LOCAL 일시 잠금 원장 확인 결과. `verified=False` 면 잠금 원장을 읽지 못해 복직을 보류."""
    locked: frozenset[UUID] = frozenset()
    verified: bool = True


async def check_temporarily_locked(conn, users: Collection[UUID], managed_conn=None) -> LockCheck:
    """선택형 LOCAL 일시 잠금(`upmutok_accounts.account_lock`) 원장 확인.
    - 스키마 미설치: `LockCheck(frozenset(), True)`
    - 원장 직접 조회 가능(`managed_conn` 또는 현재 연결 읽기 권한): 실제 잠금 집합과 `verified=True`
    - 스키마는 존재하나 원장을 읽을 수 없음: 감사 부재로 풀지 않고 `LockCheck(frozenset(), False)` (fail-closed)
    """
    ids = list(dict.fromkeys(users))
    if not ids:
        return LockCheck()
    if managed_conn is not None:
        rows = await managed_conn.fetch(_LOCKED_USERS_SQL, ids)
        return LockCheck(frozenset(row["user_id"] for row in rows), True)
    readable = await conn.fetchval(_LOCK_STATUS_SQL)
    if readable is None:
        return LockCheck()
    if readable:
        return LockCheck(frozenset(row["user_id"] for row in await conn.fetch(_LOCKED_USERS_SQL, ids)), True)
    return LockCheck(frozenset(), False)


def approved(u: str) -> str:
    return f"{u}.status = 'active'"


def deactivated(u: str) -> str:
    return f"{u}.status = 'inactive'"


def expired(u: str) -> str:
    return f"coalesce({u}.access_end_date < {_TODAY}, false)"


def usable(u: str) -> str:
    return f"({approved(u)} AND NOT {expired(u)})"


def staying(u: str) -> str:
    return f"({approved(u)} AND {u}.access_end_date IS NULL)"


def kept_grant(g: str) -> str:
    """거두지 않았고 끝나지 않은 줄(`g` 는 `user_dept_grant`). 아직 시작하지 않은 것도 듦. 끝날 그날까지이고, 끝날이 빈 줄은 안 듦: 꼭 있어야 하는데(23차 120줄) 표는 빈 값을 받음."""
    return f"({g}.revoked_at IS NULL AND {g}.valid_until >= {_TODAY})"


def has_grants(u: str) -> str:
    """살아 있는 한시 열람이 하나라도 있는지."""
    return f"EXISTS (SELECT FROM user_dept_grant g WHERE g.user_id = {u}.user_id AND {kept_grant('g')})"


def granted_depts(u: str) -> str:
    return f"ARRAY(SELECT DISTINCT g.dept_code::text FROM user_dept_grant g WHERE g.user_id = {u}.user_id AND {kept_grant('g')} AND g.valid_from <= {_TODAY} ORDER BY 1)"


def _account_sql(granted: str) -> str:
    return f"SELECT {approved('u')} AS approved, {expired('u')} AS expired, u.access_end_date, {granted} AS granted_depts FROM user_account u WHERE u.user_id = $1"


# 접수 앱은 한시 부서를 읽지 않음: 올리기에는 듣지 않고(열람 · 검색만, 23차 121줄) `rag_pipeline` 에 그 표의 권한도 없음(23차 226 ~ 231줄)
_ACCOUNT_SQL = {True: _account_sql(granted_depts("u")), False: _account_sql("'{}'::text[]")}
_USABLE_SQL = f"SELECT EXISTS (SELECT FROM user_account u WHERE u.user_id = $1 AND {usable('u')})"
_READABLE_SQL = """
SELECT EXISTS (SELECT FROM pg_catalog.pg_attribute WHERE attrelid = 'public.user_account'::regclass AND attname = 'access_end_date'
               AND NOT attisdropped AND has_column_privilege(attrelid, attnum, 'SELECT'))
"""
_GRANTS_READABLE_SQL = "SELECT coalesce(has_table_privilege(to_regclass('public.user_dept_grant'), 'SELECT'), false)"


async def is_usable(conn, user_id: UUID) -> bool:
    return await conn.fetchval(_USABLE_SQL, user_id)


async def check_readable(conn, *, grants: bool = False) -> None:
    """앱이 시작할 때: 증분 전의 DB 에서 요청마다 503 을 내며 도는 것보다 멈추는 것이 나음. `grants` 는 한시 부서도 읽는 앱인지."""
    if not await conn.fetchval(_READABLE_SQL):
        raise RuntimeError("user_account.access_end_date 가 없거나 읽을 수 없습니다. 증분 20261231_02(rag-v2.4.34)를 먼저 넣습니다")
    if grants and not await conn.fetchval(_GRANTS_READABLE_SQL):
        raise RuntimeError("user_dept_grant 표가 없거나 읽을 수 없습니다. 증분 20261231_04(rag-v2.4.36)를 먼저 넣습니다")


def closed(code: str) -> ApiError:
    return ApiError(403, code, CLOSED[code])


async def read_account(state, user_id: UUID):
    """`approved` · `expired` · `access_end_date` · `granted_depts`(앱이 `app.state.reads_dept_grants` 를 켰을 때만, 아니면 빈 목록). 계정이 없으면 None."""
    async with state.pool.acquire() as conn:
        return await conn.fetchrow(_ACCOUNT_SQL[getattr(state, "reads_dept_grants", False)], user_id)


async def refuse_closed(request: Request, ctx: "AuthContext") -> list[str]:
    """승인된 사람으로 들어온 요청마다 계정을 다시 읽어, 꺼졌거나 종료일이 지났으면 403. 돌려주는 것은 그 사람에게 지금 한시로 열린 부서. 읽지 못하면 그 오류를 그대로 올림(부르는 쪽이 503).
    연결을 기다리는 시간도 상한 안이라, 풀이 다 찼을 때 끝없이 기다리지 않음. 감사의 상한은 따로: 감사가 느린 것이 까닭을 가리지 않게."""
    if ctx.principal_type != "user" or ctx.status != "ACTIVE":
        return []
    state = request.app.state
    limit_s = getattr(state, "account_timeout_s", DEFAULT_TIMEOUT_S)
    async with asyncio.timeout(limit_s):
        row = await read_account(state, ctx.user_id)
    if row is None or not row["approved"]:
        raise closed("ACCOUNT_INACTIVE")
    if row["expired"]:
        await _record(request, ctx, row["access_end_date"].isoformat(), limit_s)
        raise closed("ACCOUNT_EXPIRED")
    return list(row["granted_depts"])


async def _record(request: Request, ctx: "AuthContext", last_day: str, limit_s: float) -> None:
    """남기지 못하거나 늦어도 막음."""
    trace = request.state.trace_id
    detail = {"via": "account", "reason": "account_expired", "access_end_date": last_day, "actor_role": ctx.role.lower(), "trace_id": trace}
    try:
        async with asyncio.timeout(limit_s), request.app.state.pool.acquire() as conn:
            await audit.record_once_a_day(conn, ctx.user_id, detail, audit.client_ip(request))
    except Exception as e:
        audit.write_failed("acl_denied", trace, e)
