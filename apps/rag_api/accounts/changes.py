"""한 계정을 바꾸는 세 일: 역할 · 이용 종료일 · 되살리기(23차 75줄).

세 일이 한 틀(`_change`)을 쓴다: 한 줄로 서는 잠금(`account_lock`)을 잡은 뒤에 요청자의 지금 역할, 설정, 바꿀 계정, 사람 수를 다시 읽어 판정하고, 바꾼 것은 같은 트랜잭션의
감사 한 줄, 허락되지 않은 것은 되돌린 뒤 `acl_denied` 한 줄. 일마다 다른 것은 판정 함수 하나(`_role` · `_end_date` · `_reactivation`)다.
바뀐 것은 그 사람의 다음 요청부터 듣고, 로그인을 끊는 것은 계정이 꺼질 때 로그인 모듈의 트리거가 한다.
"""
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from rag_api.accounts.contracts import AccountItem, EndDateRequest, ReactivateRequest, RoleChangeRequest
from rag_api.accounts.people import BY_STATUS, COLUMNS, Display, count_chiefs, not_allowed, removal_days
from rag_api.audit.later import write_later
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.documents.admin.common import _conflict
from rag_api.settings.account_lock import current_actor, lock_accounts
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.account_state import check_temporarily_locked, staying, try_lock_offboarding_user_xact, usable
from rag_shared.current_version import today_kst
from rag_shared.policy import ADMIN
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.account_permissions import CHANGE_ROLE, NOBODY, REACTIVATE, SET_END_DATE, SOLE_HOLDERS, AccountAction, Reach, reach
from rag_shared.policy_settings.roles import RolesPolicy

VIA: dict[AccountAction, str] = {CHANGE_ROLE: "account_role", SET_END_DATE: "account_end_date", REACTIVATE: "account_reactivate"}  # 막힌 것의 감사
STATUS: dict[AccountAction, str] = {action: status for status, (_, actions) in BY_STATUS.items() for action in actions}  # 어느 상태의 계정에 하는 일인지
MISSING = {"ACTIVE": "승인된 계정을 찾을 수 없습니다.", "INACTIVE": "꺼진 계정을 찾을 수 없습니다."}
TARGET_SQL = f"SELECT {COLUMNS}, {usable('u')} AS usable FROM user_account u WHERE u.user_id = $1 AND {{status}} FOR UPDATE"
ROW_SQL = f"SELECT {COLUMNS} FROM user_account u WHERE u.user_id = $1"
ROLE_SQL = "UPDATE user_account SET role = $2 WHERE user_id = $1"
END_DATE_SQL = "UPDATE user_account SET access_end_date = $2 WHERE user_id = $1"
REACTIVATE_SQL = "UPDATE user_account SET status = 'active', access_end_date = $2 WHERE user_id = $1"
OTHERS_STAY_SQL = f"SELECT EXISTS (SELECT FROM user_account u WHERE u.role = $1 AND u.user_id <> $2 AND {staying('u')})"


@dataclass(frozen=True)
class Caller:
    ctx: AuthContext
    trace_id: str
    ip: str | None
    pii_block: Collection[str]
    managed_pool: Any = None


@dataclass(frozen=True)
class Locked:
    """잠근 뒤에 다시 읽은 것."""
    conn: Any
    may: Reach
    roles: RolesPolicy
    row: Mapping[str, Any]  # 바꿀 계정
    own: bool
    managed_conn: Any = None

    @property
    def role(self) -> str:
        return self.row["role"].upper()


@dataclass(frozen=True)
class Edit:
    """바꾸는 SQL(`$1` 계정, `$2` 새 값)과 남길 감사."""
    sql: str
    value: Any
    audited: str
    detail: Mapping[str, Any]


type Judge = Callable[[Locked], Awaitable[Edit | None]]


@dataclass(frozen=True)
class Ask:
    """바꾸기 하나: 누가 어느 계정에 무슨 일을. `wanted` 는 막혔을 때 감사에 적을 요청한 값."""
    target: UUID
    action: AccountAction
    caller: Caller
    reason: str | None
    wanted: Mapping[str, Any]


class _Refused(Exception):
    """허락되지 않은 바꾸기. 트랜잭션을 되돌린 뒤 감사를 씀."""
    def __init__(self, role: str | None = None):
        self.role = role


def refused(pool, caller: Caller, target: UUID, action: AccountAction, **known: Any) -> ApiError:
    """감사 한 줄을 남기고 던질 403(22차 153줄). `from_role` 은 바꿀 계정의 역할이고, 그 계정을 읽은 뒤에 막혔을 때만 앎. 나머지는 본문을 읽었을 때만."""
    detail = {"via": VIA[action], "reason": "role_required", "actor_role": caller.ctx.role.lower(), **{field: value for field, value in known.items() if value is not None},
              "trace_id": caller.trace_id}
    write_later(pool, "acl_denied", caller.trace_id, lambda conn: audit.record(conn, "acl_denied", caller.ctx.user_id, target, detail, caller.ip))
    return not_allowed()


async def _reach_now(conn, ctx: AuthContext, roles: RolesPolicy) -> Reach:
    """기다린 뒤의 요청자와 설정으로 다시 셈."""
    actor = await current_actor(conn, ctx)
    if actor is None:
        return NOBODY
    return reach(actor, roles, await read_policy(conn, "account_permissions"), chiefs=await count_chiefs(conn))


async def _lock_and_read(conn, ask: Ask, managed_conn=None) -> Locked:
    await lock_accounts(conn)
    roles = await read_policy(conn, "roles")
    may = await _reach_now(conn, ask.caller.ctx, roles)
    if not may.take(ask.action):
        raise _Refused()
    status = STATUS[ask.action]
    row = await conn.fetchrow(TARGET_SQL.format(status=BY_STATUS[status][0]("u")), ask.target)
    if row is None:
        raise ApiError(404, "NOT_FOUND", MISSING[status])
    return Locked(conn, may, roles, row, own=ask.target == ask.caller.ctx.user_id, managed_conn=managed_conn)


async def _write(conn, ask: Ask, edit: Edit, reason: str | None) -> None:
    await conn.execute(edit.sql, ask.target, edit.value)
    await audit.record(conn, edit.audited, ask.caller.ctx.user_id, ask.target, {**edit.detail, "reason": reason, "trace_id": ask.caller.trace_id}, ask.caller.ip)


@asynccontextmanager
async def _maybe_managed(ask: Ask):
    """관리 풀 연결은 `lock_accounts` 보다 먼저 확보해 `managed_accounts` 와 획득 순서를 통일."""
    if ask.action == REACTIVATE and ask.caller.managed_pool is not None:
        async with ask.caller.managed_pool.acquire() as mconn:
            yield mconn
        return
    yield None


async def _change_locked(conns: tuple[Any, Any], ask: Ask, judge: Judge, reason: str | None) -> AccountItem:
    conn, managed_conn = conns
    locked = await _lock_and_read(conn, ask, managed_conn)
    if (edit := await judge(locked)) is not None:
        await _write(conn, ask, edit, reason)
    row = await conn.fetchrow(ROW_SQL, ask.target)
    return Display(ask.caller.ctx.user_id, locked.may, locked.roles, await removal_days(conn, [row])).item(row)


async def _change(pool, ask: Ask, judge: Judge) -> AccountItem:
    """`judge` 는 바꿀 것을 정함(이미 그 값이면 None)."""
    reason, _ = check_reason(ask.reason, ask.caller.pii_block)
    try:
        async with _maybe_managed(ask) as mconn, pool.acquire() as conn, conn.transaction():
            return await _change_locked((conn, mconn), ask, judge, reason)
    except _Refused as stopped:
        raise refused(pool, ask.caller, ask.target, ask.action, from_role=stopped.role and stopped.role.lower(), **ask.wanted) from None


async def _keep_one(locked: Locked) -> None:
    """전사 관리자나 시스템 관리자가 줄어드는 바꾸기: 종료일 없는 사람이 따로 남아야 함. 종료일이 있는 사람만 남으면 그날 뒤에 고칠 사람이 아무도 없음. 회사가 바꿀 수 없음."""
    if locked.role in SOLE_HOLDERS and not await locked.conn.fetchval(OTHERS_STAY_SQL, locked.row["role"], locked.row["user_id"]):
        raise _conflict("LAST_HOLDER", "이용 종료일 없이 남는 사람이 없게 됩니다. 이 역할의 다음 사람을 먼저 정해 주세요.")


# --- 역할 ------------------------------------------------------------------------------------------------------
async def _check_role_exists(conn, role: str, roles: RolesPolicy) -> None:
    if role not in roles.roles or not await conn.fetchval("SELECT EXISTS (SELECT FROM account_role WHERE role_id = $1)", role.lower()):
        raise ApiError(422, "VALIDATION_FAILED", f"role: '{role}' 은(는) 없는 역할입니다.", {"field": "role"})


async def _role(locked: Locked, after: str) -> Edit | None:
    await _check_role_exists(locked.conn, after, locked.roles)
    if not locked.may.allows(locked.role, after):
        raise _Refused(locked.role)
    if after == locked.role:
        return None
    # 허락된 사람에게도 막는 것. 회사가 바꿀 수 없음
    if locked.own:
        raise _conflict("OWN_ROLE", "자기 역할은 다른 사람이 바꿔야 합니다.")
    if locked.row["usable"]:  # 이미 못 쓰는 사람이면 줄어드는 것이 없음
        await _keep_one(locked)
    if locked.may.names_first(after) and locked.row["access_end_date"] is not None:  # 그날 뒤 다시 0명이 되어 이 길이 되풀이됨
        raise _conflict("HAS_END_DATE", "첫 전사 관리자는 이용 종료일이 없는 사람이어야 합니다. 종료일을 먼저 비워 주세요.")
    if locked.row["extra_depts"] and after == ADMIN:  # 25차 36줄
        raise _conflict("HAS_EXTRA_DEPTS", "겸직 부서가 있는 사람은 시스템 관리자가 될 수 없습니다. 겸직을 먼저 비워 주세요.")
    return Edit(ROLE_SQL, after.lower(), "role_dept_change", {"from_role": locked.row["role"], "to_role": after.lower()})


async def change_role(pool, target: UUID, body: RoleChangeRequest, caller: Caller) -> AccountItem:
    return await _change(pool, Ask(target, CHANGE_ROLE, caller, body.reason, {"to_role": body.role.lower()}), lambda locked: _role(locked, body.role))


# --- 이용 종료일 -------------------------------------------------------------------------------------------------
def _written(day: date | None) -> str | None:
    return day and day.isoformat()


def _check_may(locked: Locked, action: AccountAction) -> None:
    if not locked.may.may(action, locked.role):
        raise _Refused(locked.role)


def _check_other(locked: Locked) -> None:
    if locked.own:
        raise _conflict("OWN_ACCOUNT", "자기 계정은 다른 사람이 바꿔야 합니다.")


def _sooner(after: date | None, before: date | None) -> bool:
    """`after` 가 앞당긴 날인지. None 은 끝이 없음."""
    if after is None:
        return False
    return before is None or after < before


async def _end_date(locked: Locked, after: date | None) -> Edit | None:
    _check_may(locked, SET_END_DATE)
    before = locked.row["access_end_date"]
    if after == before:
        return None
    _check_other(locked)
    if _sooner(after, before):  # 늦추거나 비우는 것은 혼자 남은 사람에게도 됨
        await _keep_one(locked)
    return Edit(END_DATE_SQL, after, "role_dept_change", {"from_access_end_date": _written(before), "to_access_end_date": _written(after)})


async def set_end_date(pool, target: UUID, body: EndDateRequest, caller: Caller) -> AccountItem:
    """만료 전 계정만. 종료일이 지났어도 새벽 작업이 끄기 전이면 고칠 수 있음."""
    after = body.access_end_date
    return await _change(pool, Ask(target, SET_END_DATE, caller, body.reason, {"to_access_end_date": _written(after)}), lambda locked: _end_date(locked, after))


# --- 되살리기 ----------------------------------------------------------------------------------------------------
async def _reactivation(locked: Locked, last_day: date | None) -> Edit:
    _check_may(locked, REACTIVATE)
    if last_day is not None and last_day < today_kst():  # 되살리자마자 다시 막힘
        raise ApiError(422, "VALIDATION_FAILED", "access_end_date: 오늘이나 그 뒤여야 합니다.", {"field": "access_end_date"})
    lock_check = await check_temporarily_locked(locked.conn, [locked.row["user_id"]], locked.managed_conn)
    if not lock_check.verified:
        raise _conflict("LOCK_STATE_UNVERIFIED", "일시 잠금 상태를 확인할 수 없어 일반 복직을 보류합니다.")
    if locked.row["user_id"] in lock_check.locked:
        raise _conflict("ACCOUNT_LOCKED", "일시 잠금된 계정은 잠금 해제 절차로만 복구할 수 있습니다.")
    if not await try_lock_offboarding_user_xact(locked.conn, locked.row["user_id"]):
        raise _conflict("PURGE_IN_PROGRESS", "퇴사자 정보 삭제가 진행 중입니다. 잠시 뒤 다시 시도해 주세요.")
    return Edit(REACTIVATE_SQL, last_day, "reactivate", {"access_end_date": _written(last_day)})


async def reactivate(pool, target: UUID, body: ReactivateRequest, caller: Caller) -> AccountItem:
    """꺼진 계정만. 사람이 늘기만 하는 일이라 마지막 사람은 볼 것이 없고, 꺼진 사람은 요청자가 될 수 없어 자기 계정도 볼 것이 없음."""
    last_day = body.access_end_date
    return await _change(pool, Ask(target, REACTIVATE, caller, body.reason, {"to_access_end_date": _written(last_day)}), lambda locked: _reactivation(locked, last_day))
