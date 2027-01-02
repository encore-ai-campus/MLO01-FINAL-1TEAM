"""한 계정을 바꾸는 틀: 모든 바꾸기가 `change` 하나를 지난다(23차 75 · 120줄).

한 줄로 서는 잠금(`account_lock`)을 잡은 뒤에 요청자의 지금 역할, 설정, 바꿀 계정, 사람 수를 다시 읽어 판정하고, 바꾼 것은 같은 트랜잭션의 감사 한 줄, 허락되지 않은 것은 되돌린 뒤
`acl_denied` 한 줄. 일마다 다른 것은 판정 함수(`Judge`) 하나다: `changes`(역할 · 종료일 · 바로 끄기 · 되살리기)와 `dept_access`(한시 열람 · 겸직).
겸직으로 다른 부서 A급이 새로 열리거나 더 오래 열리는지는 일마다 묻지 않고 틀이 바꾸기 앞뒤를 견준다: 어느 일을 어떤 차례로 이어도 그 문을 지난다.
바뀐 것은 그 사람의 다음 요청부터 듣고, 로그인을 끊는 것은 계정이 꺼질 때 로그인 모듈의 트리거가 한다.
"""
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from rag_api.accounts.contracts import AccountItem
from rag_api.accounts.people import BY_STATUS, COLUMNS, Display, count_chiefs, not_allowed
from rag_api.audit.later import write_later
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.documents.admin.common import _conflict
from rag_api.settings.account_lock import current_actor, lock_accounts
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.account_state import LockCheck, check_temporarily_locked, lock_login_user, staying
from rag_shared.audit import last_account_events
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.account_permissions import ACTIONS, CHANGE_ROLE, DEACTIVATE, GRANT_DEPT, NOBODY, REACTIVATE, SET_END_DATE, SET_EXTRA_DEPTS, SOLE_HOLDERS, AccountAction, Reach, reach
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.policy_settings.roles import RolesPolicy

VIA: dict[AccountAction, str] = {CHANGE_ROLE: "account_role", SET_END_DATE: "account_end_date", REACTIVATE: "account_reactivate", GRANT_DEPT: "account_dept_grant",
                                 SET_EXTRA_DEPTS: "account_extra_depts", DEACTIVATE: "account_deactivate"}  # 막힌 것의 감사
STATUSES: dict[AccountAction, list[str]] = {action: [status for status, (_, actions) in BY_STATUS.items() if action in actions] for action in ACTIONS}  # 어느 상태의 계정에 하는 일인지
MISSING = {"ACTIVE": "승인된 계정을 찾을 수 없습니다.", "INACTIVE": "꺼진 계정을 찾을 수 없습니다."}
ROW_SQL = f"SELECT {COLUMNS} FROM user_account u WHERE u.user_id = $1"
TARGET_SQL = ROW_SQL + " AND ({status}) FOR UPDATE"
TRIES = 5  # 그 계정의 일이 앞날의 때로 남아 있으면(서버 시계가 틀림) 끝없이 돌지 않게
OTHERS_STAY_SQL = f"SELECT EXISTS (SELECT FROM user_account u WHERE u.role = $1 AND u.user_id <> $2 AND {staying('u')})"


@dataclass(frozen=True)
class Caller:
    ctx: AuthContext
    trace_id: str
    ip: str | None
    pii_policy: InputPiiPolicy


@dataclass(frozen=True)
class Asked:
    """바꾸기 하나: 누가 어느 계정에 무슨 일을. 경로의 문(`routes._changer`)이 만들고, 일의 이름은 거기 한 번만 적음."""
    pool: Any
    target: UUID
    action: AccountAction
    caller: Caller
    managed_conn: Any = None


@asynccontextmanager
async def maybe_managed(managed_pool: Any):
    """관리 풀 연결은 `lock_accounts` 보다 먼저 확보해 `managed_accounts` 와 획득 순서를 통일."""
    if managed_pool is not None:
        async with managed_pool.acquire() as mconn:
            yield mconn
        return
    yield None


@dataclass(frozen=True)
class Locked:
    """잠근 뒤에 다시 읽은 것."""
    conn: Any
    action: AccountAction
    may: Reach
    roles: RolesPolicy
    row: Mapping[str, Any]  # 바꿀 계정
    actor: UUID
    reason: str | None  # 개인정보를 가린 적은 글

    @property
    def role(self) -> str:
        return self.row["role"].upper()

    @property
    def own(self) -> bool:
        return self.row["user_id"] == self.actor


@dataclass(frozen=True)
class Edit:
    """바꾸는 SQL(`$1` 계정, 그 뒤 `args`, 없으면 감사만)과 남길 감사. 적은 글은 감사의 `reason` 이고, `detail` 이 그 칸을 쓰면 `detail` 의 것이 남음."""
    sql: str | None
    args: tuple[Any, ...]
    audited: str
    detail: Mapping[str, Any]


type Judge = Callable[[Locked], Awaitable[Edit | None]]


class Refused(Exception):
    """허락되지 않은 바꾸기. 트랜잭션을 되돌린 뒤 감사를 씀."""
    def __init__(self, role: str | None = None, opened: list[str] | None = None, message: str | None = None):
        self.role, self.opened, self.message = role, opened, message


class _Behind(Exception):
    """잠금을 기다리는 사이에 이 계정을 끄거나 되살린 감사가 이 트랜잭션보다 뒤의 때로 남음. 그대로 쓰면 앞의 일로 읽힘(감사의 때는 트랜잭션이 시작한 때이고 앱이 적지 못함)."""


def refused(asked: Asked, **known: Any) -> ApiError:
    """감사 한 줄을 남기고 던질 403(22차 153줄). `from_role` 은 바꿀 계정의 역할이고, 그 계정을 읽은 뒤에 막혔을 때만 앎. 나머지는 본문을 읽었을 때만."""
    caller = asked.caller
    detail = {"via": VIA[asked.action], "reason": "role_required", "actor_role": caller.ctx.role.lower(), **{field: value for field, value in known.items() if value is not None},
              "trace_id": caller.trace_id}
    write_later(asked.pool, "acl_denied", caller.trace_id, lambda conn: audit.record(conn, "acl_denied", caller.ctx.user_id, asked.target, detail, caller.ip))
    return not_allowed()


async def _reach_now(conn, ctx: AuthContext, roles: RolesPolicy) -> Reach:
    """기다린 뒤의 요청자와 설정으로 다시 셈."""
    actor = await current_actor(conn, ctx)
    if actor is None:
        return NOBODY
    return reach(actor, roles, await read_policy(conn, "account_permissions"), chiefs=await count_chiefs(conn))


async def _lock_and_read(conn, asked: Asked, reason: str | None) -> Locked:
    await lock_accounts(conn)
    await lock_login_user(conn, asked.target)
    roles = await read_policy(conn, "roles")
    may = await _reach_now(conn, asked.caller.ctx, roles)
    if not may.take(asked.action):
        raise Refused()
    statuses = STATUSES[asked.action]
    row = await conn.fetchrow(TARGET_SQL.format(status=" OR ".join(BY_STATUS[status][0]("u") for status in statuses)), asked.target)
    if row is None:
        raise ApiError(404, "NOT_FOUND", MISSING[statuses[0]])
    return Locked(conn, asked.action, may, roles, row, asked.caller.ctx.user_id, reason)


async def _write(locked: Locked, asked: Asked, edit: Edit) -> Mapping[str, Any]:
    """바꾼 뒤의 계정. 감사는 막힐 것을 모두 본 뒤에: 되돌아간 것이 감사의 수(지표)에 세어지지 않게."""
    await _check_latest(locked, edit)
    if edit.sql is not None:
        await locked.conn.execute(edit.sql, asked.target, *edit.args)
    row = await locked.conn.fetchrow(ROW_SQL, asked.target)
    _check_extra_a(locked, row)
    await audit.record(locked.conn, edit.audited, locked.actor, asked.target, {"reason": locked.reason, **edit.detail, "trace_id": asked.caller.trace_id}, asked.caller.ip)
    return row


def _opened(roles: RolesPolicy, row: Mapping[str, Any]) -> dict[str, date]:
    """겸직으로 A급이 열려 있는 부서와 그 마지막 날. 못 쓰는 계정에는 없음: 되살리거나 지난 종료일을 늦추는 것도 다시 여는 것."""
    if not row["usable"]:
        return {}
    return dict.fromkeys(roles.opened_by_extra(row["role"].upper(), row["dept_code"], row["extra_depts"]), row["access_end_date"] or date.max)


def _check_extra_a(locked: Locked, after: Mapping[str, Any]) -> None:
    """겸직으로 다른 부서 A급이 새로 열리거나, 열린 것의 끝이 늦어지면 `open_extra_a` 가 있는 사람만: 누가 정한 끝을 남이 없애는 것도 여는 것."""
    before = _opened(locked.roles, locked.row)
    wider = sorted(dept for dept, last in _opened(locked.roles, after).items() if last > before.get(dept, date.min))
    if not wider or locked.may.opens_extra_a:
        return
    who = " · ".join(locked.roles.names_with("open_extra_a"))
    can_remove = locked.action != SET_EXTRA_DEPTS and locked.may.may(SET_EXTRA_DEPTS, locked.role)  # 못 빼는 사람에게 빼라고 하지 않음
    first = "겸직 부서를 먼저 빼거나, " if can_remove else ""
    raise Refused(locked.role, wider, f"이 바꾸기로 겸직 부서({', '.join(wider)})의 A급 문서가 열리거나 더 오래 열립니다. {first}{who}에게 요청해 주세요.")


async def _check_latest(locked: Locked, edit: Edit) -> None:
    if edit.audited in (DEACTIVATE, REACTIVATE) and await last_account_events(locked.conn, await locked.conn.fetchval("SELECT now()"), [locked.row["user_id"]]):
        raise _Behind()


async def _change_locked(conn, asked: Asked, judge: Judge, reason: str | None) -> AccountItem:
    locked = await _lock_and_read(conn, asked, reason)
    edit, row = await judge(locked), locked.row
    if edit is not None:
        row = await _write(locked, asked, edit)
    lock_check = await check_temporarily_locked(conn, [row["user_id"]], asked.managed_conn) if row["status"] == "inactive" else LockCheck()
    [item] = await Display(locked.actor, locked.may, locked.roles, lock_check).items(conn, [row])
    return item


async def _once(asked: Asked, judge: Judge, reason: str | None) -> AccountItem | None:
    """트랜잭션 하나로 해 봄. 때가 뒤졌으면 되돌리고 None."""
    try:
        async with asked.pool.acquire() as conn, conn.transaction():
            return await _change_locked(conn, asked, judge, reason)
    except _Behind:
        return None


async def _in_order(asked: Asked, judge: Judge, reason: str | None) -> AccountItem:
    """새 트랜잭션은 밀리게 한 감사보다 뒤. 또 밀리려면 그사이 또 누가 끄거나 되살려야 함."""
    for _ in range(TRIES):
        if (item := await _once(asked, judge, reason)) is not None:
            return item
    raise ApiError(503, "SERVICE_UNAVAILABLE", "같은 계정을 다른 곳에서 바꾸고 있습니다. 잠시 뒤 다시 해 주세요.")


async def change(asked: Asked, written: str | None, wanted: Mapping[str, Any], judge: Judge) -> AccountItem:
    """`judge` 는 바꿀 것을 정함(이미 그 값이면 None). `written` 은 사람이 적은 글, `wanted` 는 막혔을 때 감사에 적을 요청한 값."""
    reason, _ = check_reason(written, asked.caller.pii_policy)
    try:
        return await _in_order(asked, judge, reason)
    except Refused as stopped:
        raise _forbidden(asked, stopped, wanted) from None


def _forbidden(asked: Asked, stopped: Refused, wanted: Mapping[str, Any]) -> ApiError:
    error = refused(asked, from_role=stopped.role and stopped.role.lower(), opens_extra_a=stopped.opened, **wanted)
    return not_allowed(stopped.message, reason="OPENS_EXTRA_A", depts=stopped.opened) if stopped.message else error


# --- 여러 일이 함께 묻는 것 ------------------------------------------------------------------------------------------
def invalid(field: str, message: str) -> ApiError:
    return ApiError(422, "VALIDATION_FAILED", f"{field}: {message}", {"field": field})


def check_active(locked: Locked) -> None:
    """꺼진 계정에도 거두기는 하는 일에서, 새로 여는 쪽."""
    if locked.row["status"] != "active":
        raise ApiError(404, "NOT_FOUND", MISSING["ACTIVE"])


def check_may(locked: Locked) -> None:
    if not locked.may.may(locked.action, locked.role):
        raise Refused(locked.role)


def check_other(locked: Locked) -> None:
    if locked.own:
        raise _conflict("OWN_ACCOUNT", "자기 계정은 다른 사람이 바꿔야 합니다.")


async def keep_one(locked: Locked, way_out: str = "이 역할의 다음 사람을 먼저 정해 주세요.") -> None:
    """전사 관리자나 시스템 관리자가 줄어드는 바꾸기: 종료일 없는 사람이 따로 남아야 함. 종료일이 있는 사람만 남으면 그날 뒤에 고칠 사람이 아무도 없음. 회사가 바꿀 수 없음."""
    if locked.role in SOLE_HOLDERS and not await locked.conn.fetchval(OTHERS_STAY_SQL, locked.row["role"], locked.row["user_id"]):
        raise _conflict("LAST_HOLDER", "이용 종료일 없이 남는 사람이 없게 됩니다. " + way_out)
