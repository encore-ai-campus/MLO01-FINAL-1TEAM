"""계정을 다루는 사람이 무엇을 할 수 있는지와 계정 찾기. 판정은 설정 `account_permissions` 와 거기서 고정한 것(`Reach`)."""
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from rag_api.accounts.contracts import AccountItem, AccountListResponse, AccountQuery, AssignableRole
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_shared.account_state import LockCheck, approved, check_temporarily_locked, deactivated
from rag_shared.audit import EVER, last_account_events
from rag_shared.current_version import today_kst
from rag_shared import offboarding
from rag_shared.policy.who import COMPANY_ADMIN
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.account_permissions import ACTIONS, CHANGE_ROLE, REACTIVATE, SET_END_DATE, AccountAction, AccountPermissions, Reach, reach
from rag_shared.policy_settings.offboarding_purge import OffboardingPurge
from rag_shared.policy_settings.roles import FIRST_ROLES, RolesPolicy
from rag_shared.sql import Sql, render

# 계정의 상태 → (그 상태의 SQL, 그때 할 수 있는 일)
BY_STATUS: dict[str, tuple[Callable[[str], str], tuple[AccountAction, ...]]] = {
    "ACTIVE": (approved, (CHANGE_ROLE, SET_END_DATE)),
    "INACTIVE": (deactivated, (REACTIVATE,)),
}
COLUMNS = "u.user_id, u.name, u.dept_code, u.extra_depts, u.role, u.status, u.access_end_date"
CHIEFS_SQL = "SELECT count(*) FROM user_account u WHERE u.role = $1"  # 상태와 무관하게 셈: 전사 관리자가 잠기거나 만료돼도 시스템 관리자가 새로 앉히지 못하게
LIST_SQL = f"""
SELECT {COLUMNS} FROM user_account u WHERE {{where}}
ORDER BY u.name, u.user_id LIMIT {{fetch_size}}
"""
COUNT_SQL = "SELECT count(*) FROM user_account u WHERE {where}"


@dataclass(frozen=True)
class Asker:
    """찾기를 부른 사람과 요청에 고정한 설정."""
    ctx: AuthContext
    roles: RolesPolicy
    rules: AccountPermissions
    managed_pool: Any = None


def not_allowed() -> ApiError:
    return ApiError(403, "ROLE_REQUIRED", "이 계정에 이 일을 할 권한이 없습니다.")


async def count_chiefs(conn) -> int:
    """상태와 관계없이 센 전사 관리자 계정의 수."""
    return await conn.fetchval(CHIEFS_SQL, COMPANY_ADMIN.lower())


async def can_change_roles(pool, ctx: AuthContext, roles: RolesPolicy, rules: AccountPermissions) -> bool:
    """화면 메뉴의 계정 관리 가능 여부: 기본 규칙이나 전사 관리자 역할만으로 정해지면 DB 를 보지 않고,
    첫 전사 관리자 한 명 길일 때만 상태 무관 전사 관리자 수로 `reach` 를 계산."""
    if reach(ctx, roles, rules, chiefs=1).take(*ACTIONS):
        return True
    if not reach(ctx, roles, rules, chiefs=0).take(*ACTIONS):
        return False
    if pool is None:
        return True
    async with pool.acquire() as conn:
        return bool(reach(ctx, roles, rules, chiefs=await count_chiefs(conn)).take(*ACTIONS))


@dataclass(frozen=True)
class Display:
    """계정을 응답에 낼 때 보는 것: 누가 보는지, 역할의 이름, 퇴사자 폐기의 설정과 꺼진 때."""
    user_id: UUID
    may: Reach
    roles: RolesPolicy
    removal: Mapping[UUID, date | None]
    lock_check: LockCheck = LockCheck()

    def _blocked(self, row: Mapping[str, Any], status: str) -> bool:
        if row["user_id"] == self.user_id:
            return True
        if status != "INACTIVE":
            return False
        return (not self.lock_check.verified) or row["user_id"] in self.lock_check.locked

    def item(self, row: Mapping[str, Any]) -> AccountItem:
        role, status = row["role"].upper(), row["status"].upper()
        return AccountItem(
            user_id=row["user_id"], name=row["name"], dept_code=row["dept_code"], extra_depts=list(row["extra_depts"]), role=role, role_name=self.roles.name_of(role),
            status=status, access_end_date=row["access_end_date"], can=[] if self._blocked(row, status) else [action for action in BY_STATUS[status][1] if self.may.may(action, role)],
            personal_data_removal_on=self.removal.get(row["user_id"]))


async def removal_days(conn, rows: Iterable[Mapping[str, Any]]) -> dict[UUID, date | None]:
    """계정마다 이메일 · 사번이 문서에서 지워지는 가장 빠른 날. 셈은 퇴사자 폐기가 쓰는 것(`rag_shared.offboarding`).
    shortcut: 폐기를 켜기 전에 꺼진 사람은 폐기가 고르지 않는데도 날이 나옴(켠 때는 rag_app 이 읽지 못하는 표에 있음), 그 구분이 필요하면 그 칸을 읽게 함."""
    policy: OffboardingPurge = await read_policy(conn, "offboarding_purge")
    today, days, closed = today_kst(), {}, []
    for row in rows:
        if row["status"] == "inactive":
            closed.append(row["user_id"])
        elif policy.enabled and row["access_end_date"] is not None:
            days[row["user_id"]] = policy.planned_removal(row["access_end_date"], today)
    if closed:
        events = {event.user_id: event for event in await last_account_events(conn, EVER, closed)}
        days |= await offboarding.removal_days(conn, policy, events, closed)
    return days


def _in_order(roles: RolesPolicy) -> list[str]:
    """처음부터 있는 역할, 그다음 회사가 만든 역할(이름 차례). DB 의 JSON 은 적은 차례를 두지 않음."""
    return [*FIRST_ROLES, *sorted(roles.roles.keys() - FIRST_ROLES.keys())]


def _shown(may: Reach, status: str, u: str = "u") -> Sql:
    """요청자에게 보이는 계정: 그 상태에서 할 수 있는 일이 하나라도 있는 역할의 사람."""
    in_status, actions = BY_STATUS[status]
    where = Sql(in_status(u))
    return where if may.everyone else where + Sql(f" AND {u}.role = ANY($?::text[])", ([role.lower() for role in may.take(*actions)],))


def _matching(query: AccountQuery, may: Reach) -> Sql:
    where = _shown(may, query.status)
    if query.role is not None:
        where += Sql(" AND u.role = $?", (query.role.lower(),))
    if query.q is not None:
        where += Sql(" AND strpos(lower(u.name), lower($?::text)) > 0", (query.q,))
    if query.dept_code is not None:
        where += Sql(" AND u.dept_code = $?", (query.dept_code,))
    return where


async def _check_locks_from_pool(managed_pool, inactive_ids: list[UUID]) -> LockCheck:
    if not inactive_ids:
        return LockCheck()
    async with managed_pool.acquire() as mconn:
        return await check_temporarily_locked(None, inactive_ids, mconn)


async def list_accounts(pool, query: AccountQuery, asker: Asker) -> AccountListResponse:
    """요청자가 다룰 수 있는 계정만."""
    roles = asker.roles
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        may = reach(asker.ctx, roles, asker.rules, chiefs=await count_chiefs(conn))
        if not may.take(CHANGE_ROLE, SET_END_DATE, REACTIVATE):
            raise not_allowed()
        where = _matching(query, may)
        sql, args = render(COUNT_SQL, where=where)
        total = await conn.fetchval(sql, *args)
        if query.cursor is not None:
            # 보이지 않는 사람의 번호는 없는 번호와 같음: 아니면 그 이름이 어디쯤인지 알려 줌. 거르기는 안 봄: 쪽 사이에 그 사람의 역할이나 부서가 바뀌어도 이어 읽게
            where += (Sql(" AND (u.name, u.user_id) > (SELECT c.name, c.user_id FROM user_account c WHERE c.user_id = $? AND ", (query.cursor,))
                      + _shown(may, query.status, "c") + Sql(")"))
        sql, args = render(LIST_SQL, where=where, fetch_size=query.limit + 1)
        rows = await conn.fetch(sql, *args)
        page = rows[:query.limit]
        removal = await removal_days(conn, page)
        inactive_ids = [r["user_id"] for r in page if r["status"] == "inactive"]
        lock_check = None if asker.managed_pool is not None else await check_temporarily_locked(conn, inactive_ids)
    if lock_check is None:
        lock_check = await _check_locks_from_pool(asker.managed_pool, inactive_ids)
    display = Display(asker.ctx.user_id, may, roles, removal, lock_check)
    return AccountListResponse(
        total=total, assignable_roles=[AssignableRole(role=key, name=roles.name_of(key)) for key in _in_order(roles) if key in may.give],
        accounts=[display.item(row) for row in page], next_cursor=page[-1]["user_id"] if len(rows) > len(page) else None)
