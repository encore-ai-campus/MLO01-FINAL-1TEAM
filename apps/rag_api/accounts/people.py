"""계정을 다루는 사람이 무엇을 할 수 있는지와 계정 찾기. 판정은 설정 `account_permissions` 와 거기서 고정한 것(`Reach`)."""
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from rag_api.accounts.contracts import AccountItem, AccountListResponse, AccountQuery, AssignableRole, DeactivateCause, DeptGrant
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_shared.account_state import LockCheck, approved, check_temporarily_locked, deactivated, has_grants, kept_grant, usable
from rag_shared.audit import EVER, last_account_events
from rag_shared.current_version import today_kst
from rag_shared import offboarding
from rag_shared.policy import ADMIN
from rag_shared.policy.who import COMPANY_ADMIN
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.account_permissions import ACTIONS, CHANGE_ROLE, DEACTIVATE, GRANT_DEPT, REACTIVATE, SET_END_DATE, SET_EXTRA_DEPTS, AccountAction, AccountPermissions, Reach, reach
from rag_shared.policy_settings.offboarding_purge import CAUSES, OffboardingPurge
from rag_shared.policy_settings.roles import FIRST_ROLES, RolesPolicy
from rag_shared.sql import Sql, joined, render

# 계정의 상태 → (그 상태의 SQL, 그때 할 수 있는 일)
BY_STATUS: dict[str, tuple[Callable[[str], str], tuple[AccountAction, ...]]] = {
    "ACTIVE": (approved, (CHANGE_ROLE, SET_END_DATE, DEACTIVATE, SET_EXTRA_DEPTS, GRANT_DEPT)),
    "INACTIVE": (deactivated, (REACTIVATE, DEACTIVATE, SET_EXTRA_DEPTS, GRANT_DEPT)),
}
# 꺼진 계정에는 거두기만 하는 일 → 거둘 것이 있는지
TAKE_BACK: dict[AccountAction, Callable[[str], str]] = {SET_EXTRA_DEPTS: lambda u: f"cardinality({u}.extra_depts) > 0", GRANT_DEPT: has_grants}
COLUMNS = f"u.user_id, u.name, u.dept_code, u.extra_depts, u.role, u.status, u.access_end_date, {usable('u')} AS usable"
GRANTS_SQL = f"SELECT g.user_id, g.grant_id, g.dept_code, g.valid_from, g.valid_until FROM user_dept_grant g WHERE g.user_id = ANY($1::uuid[]) AND {kept_grant('g')} ORDER BY g.valid_from, g.dept_code"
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


def not_allowed(message: str = "이 계정에 이 일을 할 권한이 없습니다.", **detail: Any) -> ApiError:
    return ApiError(403, "ROLE_REQUIRED", message, {"detail": detail} if detail else None)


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


async def _grants_by_user(conn, rows: list[Mapping[str, Any]]) -> dict[UUID, list[DeptGrant]]:
    grants: dict[UUID, list[DeptGrant]] = defaultdict(list)
    for grant in await conn.fetch(GRANTS_SQL, [row["user_id"] for row in rows]):
        grants[grant["user_id"]].append(DeptGrant(**{name: grant[name] for name in DeptGrant.model_fields}))
    return grants


@dataclass(frozen=True)
class Display:
    """계정을 응답의 꼴로: 누가(`user_id`) 보는지, 그 사람이 할 수 있는 일, 역할의 이름."""
    user_id: UUID
    may: Reach
    roles: RolesPolicy
    lock_check: LockCheck = LockCheck()

    def _lock_blocked(self, row: Mapping[str, Any]) -> bool:
        if row["status"] != "inactive":
            return False
        return not self.lock_check.verified or row["user_id"] in self.lock_check.locked

    async def items(self, conn, rows: list[Mapping[str, Any]]) -> list[AccountItem]:
        """값이 지워지는 날과 살아 있는 한시 열람은 한 쪽의 사람들 것을 한 번에 읽음."""
        removal, grants = await removal_days(conn, rows), await _grants_by_user(conn, rows)
        return self.build_items(rows, removal, grants)

    def build_items(self, rows: list[Mapping[str, Any]], removal: Mapping[UUID, date | None],
                    grants: Mapping[UUID, list[DeptGrant]]) -> list[AccountItem]:
        return [self._item(row, removal.get(row["user_id"]), grants.get(row["user_id"], [])) for row in rows]

    def _can(self, row: Mapping[str, Any], role: str, lent: bool) -> list[AccountAction]:
        """요청자가 이 계정에 할 수 있는 일. 어떻게 보내도 막힐 일은 뺌."""
        if row["user_id"] == self.user_id:
            return []
        status = row["status"].upper()
        return [action for action in BY_STATUS[status][1] if self.may.may(action, role) and self._gets_through(action, row, lent)]

    def _can_add_extra(self, row: Mapping[str, Any], role: str, takes_more: bool) -> bool:
        if not takes_more or not row["usable"]:
            return False
        return self._may_open_a(self.roles.extra_opens_a(role))

    def _gets_through(self, action: AccountAction, row: Mapping[str, Any], lent: bool) -> bool:
        """설정이 허락한 일이 지나갈 수 있는지: 시스템 관리자와 꺼진 계정은 남은 부서를 거두기만, 겸직으로 A급이 열리는 쪽은 `open_extra_a` 가 있는 사람만."""
        role = row["role"].upper()
        takes_more = row["status"] == "active" and role != ADMIN  # 새 부서를 열 수 있는 계정
        if action == GRANT_DEPT:
            return lent or takes_more
        if action == SET_EXTRA_DEPTS and not row["extra_depts"]:
            return self._can_add_extra(row, role, takes_more)
        if action in (REACTIVATE, DEACTIVATE) and self._lock_blocked(row):
            return False
        if action == REACTIVATE:
            return self._may_open_a(self.roles.opened_by_extra(role, row["dept_code"], row["extra_depts"]))
        return True

    def _may_open_a(self, opened: Collection[str] | bool) -> bool:
        return self.may.opens_extra_a or not opened

    def _held(self, row: Mapping[str, Any], role: str) -> bool:
        """겸직 부서의 A급이 이 역할이나 이 요청자가 줄 수 있는 역할에서 열려, 되살리기 · 역할 올리기 · 종료일 늦추기가 막힐 수 있는 계정인지."""
        opened = [key for key in {role, *self.may.give} if self.roles.opened_by_extra(key, row["dept_code"], row["extra_depts"])]
        return not self._may_open_a(opened)

    def _item(self, row: Mapping[str, Any], removal: date | None, grants: list[DeptGrant]) -> AccountItem:
        role, status = row["role"].upper(), row["status"].upper()
        return AccountItem(
            user_id=row["user_id"], name=row["name"], dept_code=row["dept_code"], extra_depts=list(row["extra_depts"]), dept_grants=grants, role=role, role_name=self.roles.name_of(role),
            status=status, access_end_date=row["access_end_date"], can=self._can(row, role, bool(grants)),
            extra_a_blocked=self._held(row, role), personal_data_removal_on=removal)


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


async def _causes(conn, may: Reach) -> list[DeactivateCause]:
    """까닭마다 지금 끄면 지워지는 날. 셈은 폐기가 쓰는 것."""
    if not may.take(DEACTIVATE):
        return []
    policy: OffboardingPurge = await read_policy(conn, "offboarding_purge")
    now = datetime.now(UTC)
    return [DeactivateCause(cause=cause, personal_data_removal_on=policy.removal_on(now, cause) if policy.enabled else None) for cause in CAUSES]


def _in_order(roles: RolesPolicy) -> list[str]:
    """처음부터 있는 역할, 그다음 회사가 만든 역할(이름 차례). DB 의 JSON 은 적은 차례를 두지 않음."""
    return [*FIRST_ROLES, *sorted(roles.roles.keys() - FIRST_ROLES.keys())]


def _shown(may: Reach, status: str, u: str = "u") -> Sql:
    """요청자에게 보이는 계정: 그 상태에서 할 수 있는 일이 하나라도 있는 역할의 사람. 꺼진 계정에 거두기만 할 수 있으면 거둘 것이 있는 사람만."""
    in_status, actions = BY_STATUS[status]
    where = Sql(in_status(u))
    if may.everyone:
        return where
    only_back = [action for action in actions if status == "INACTIVE" and action in TAKE_BACK]
    seen = [_in_roles(may, u, *(action for action in actions if action not in only_back)),
            *(_in_roles(may, u, action) + Sql(f" AND {TAKE_BACK[action](u)}") for action in only_back)]
    return where + Sql(" AND (") + joined(seen, " OR ") + Sql(")")


def _in_roles(may: Reach, u: str, *actions: AccountAction) -> Sql:
    return Sql(f"{u}.role = ANY($?::text[])", ([role.lower() for role in may.take(*actions)],))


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
        if not may.take(*ACTIONS):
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
        removal, grants, causes = await removal_days(conn, page), await _grants_by_user(conn, page), await _causes(conn, may)
        inactive_ids = [r["user_id"] for r in page if r["status"] == "inactive"]
        lock_check = None if asker.managed_pool is not None else await check_temporarily_locked(conn, inactive_ids)
    if lock_check is None:
        lock_check = await _check_locks_from_pool(asker.managed_pool, inactive_ids)
    accounts = Display(asker.ctx.user_id, may, roles, lock_check).build_items(page, removal, grants)
    return AccountListResponse(
        total=total, assignable_roles=[AssignableRole(role=key, name=roles.name_of(key)) for key in _in_order(roles) if key in may.give],
        deactivate_causes=causes, accounts=accounts, next_cursor=page[-1]["user_id"] if len(rows) > len(page) else None)
