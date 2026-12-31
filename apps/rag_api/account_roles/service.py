"""승인된 계정의 역할을 찾고 바꿈. 누가 어느 역할을 주고 거두는지는 설정 `account_permissions` 와 거기서 고정한 것(`Reach`).

한 줄로 서는 잠금(`account_lock`)을 잡은 뒤에 요청자의 지금 역할, 설정, 바꿀 계정, 사람 수를 다시 읽어 판정한다. 바꾼 것은 같은 트랜잭션의
`role_dept_change` 한 줄, 허락되지 않은 것은 되돌린 뒤 `acl_denied`(`via = account_role`) 한 줄. 바뀐 역할은 그 사람의 다음 요청부터 듣고 로그인은 끊지 않는다.
"""
from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

from rag_api.account_roles.contracts import AccountItem, AccountListResponse, AccountQuery, AssignableRole, RoleChangeRequest
from rag_api.audit.later import write_later
from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.documents.admin.common import _conflict
from rag_api.settings.account_lock import current_actor, lock_accounts
from rag_api.shared.reasons import check_reason
from rag_shared import audit
from rag_shared.policy import ADMIN
from rag_shared.policy.who import COMPANY_ADMIN
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.account_permissions import NOBODY, SOLE_HOLDERS, AccountPermissions, Reach, reach
from rag_shared.policy_settings.roles import FIRST_ROLES, RolesPolicy
from rag_shared.sql import Sql, render

VIA = "account_role"
HOLDERS_SQL = "SELECT count(*) FROM user_account WHERE role = $1 AND status = 'active'"  # 그 역할로 일할 수 있는 사람. 마지막 한 사람을 남기는 데 씀
CHIEFS_SQL = "SELECT count(*) FROM user_account WHERE role = $1"  # 잠기거나 꺼졌거나 승인 전인 계정도 셈: 전사 관리자를 잠근 뒤 새로 앉히지 못하게
LIST_SQL = """
SELECT u.user_id, u.name, u.dept_code, u.extra_depts, u.role FROM user_account u WHERE {where}
ORDER BY u.name, u.user_id LIMIT {fetch_size}
"""
COUNT_SQL = "SELECT count(*) FROM user_account u WHERE {where}"
TARGET_SQL = "SELECT user_id, name, dept_code, extra_depts, role FROM user_account WHERE user_id = $1 AND status = 'active' FOR UPDATE"


@dataclass(frozen=True)
class Caller:
    ctx: AuthContext
    trace_id: str
    ip: str | None
    pii_block: Collection[str]


@dataclass(frozen=True)
class Asker:
    """찾기를 부른 사람과 요청에 고정한 설정."""
    ctx: AuthContext
    roles: RolesPolicy
    rules: AccountPermissions

    def reach(self, chiefs: int) -> Reach:
        return reach(self.ctx, self.roles, self.rules, chiefs=chiefs)


class _Refused(Exception):
    """허락되지 않은 바꾸기. 트랜잭션을 되돌린 뒤 감사를 씀."""
    def __init__(self, before: str | None = None):
        self.before = before


def refused(pool, caller: Caller, target: UUID, **known: str | None) -> ApiError:
    """감사 한 줄을 남기고 던질 403(22차 153줄). `from_role` 은 바꿀 계정을 읽은 뒤에 막혔을 때만, `to_role` 은 본문을 읽었을 때만 앎."""
    roles = {field: role.lower() for field, role in known.items() if role}
    detail = {"via": VIA, "reason": "role_required", "actor_role": caller.ctx.role.lower(), **roles, "trace_id": caller.trace_id}
    write_later(pool, "acl_denied", caller.trace_id, lambda conn: audit.record(conn, "acl_denied", caller.ctx.user_id, target, detail, caller.ip))
    return not_allowed()


def not_allowed() -> ApiError:
    return ApiError(403, "ROLE_REQUIRED", "이 역할을 바꿀 권한이 없습니다.")


async def _holders(conn, role: str) -> int:
    return await conn.fetchval(HOLDERS_SQL, role.lower())


async def _chiefs(conn) -> int:
    return await conn.fetchval(CHIEFS_SQL, COMPANY_ADMIN.lower())


async def can_change_roles(pool, ctx: AuthContext, roles: RolesPolicy, rules: AccountPermissions) -> bool:
    """화면 메뉴의 역할 바꾸기 가능 여부(결정 18): 기본 규칙이나 전사 관리자 역할만으로 정해지면 DB 를 보지 않고,
    첫 전사 관리자 한 명 길일 때만 상태 무관 전사 관리자 수로 `reach` 를 계산."""
    if reach(ctx, roles, rules, chiefs=1).take:
        return True
    if not reach(ctx, roles, rules, chiefs=0).take:
        return False
    if pool is None:
        return True
    async with pool.acquire() as conn:
        return bool(reach(ctx, roles, rules, chiefs=await _chiefs(conn)).take)


def _item(row, roles: RolesPolicy) -> AccountItem:
    role = row["role"].upper()
    return AccountItem(user_id=row["user_id"], name=row["name"], dept_code=row["dept_code"], extra_depts=list(row["extra_depts"]), role=role,
                       role_name=roles.name_of(role))


def _in_order(roles: RolesPolicy) -> list[str]:
    """처음부터 있는 역할, 그다음 회사가 만든 역할(이름 차례). DB 의 JSON 은 적은 차례를 두지 않음."""
    return [*FIRST_ROLES, *sorted(roles.roles.keys() - FIRST_ROLES.keys())]


def _shown(may: Reach, u: str = "u") -> Sql:
    """요청자에게 보이는 계정: 승인된 사람 가운데 그 역할을 바꿀 수 있는 사람."""
    active = Sql(f"{u}.status = 'active'")
    return active if may.everyone else active + Sql(f" AND {u}.role = ANY($?::text[])", ([role.lower() for role in may.take],))


def _matching(query: AccountQuery, may: Reach) -> Sql:
    where = _shown(may)
    if query.role is not None:
        where += Sql(" AND u.role = $?", (query.role.lower(),))
    if query.q is not None:
        where += Sql(" AND strpos(lower(u.name), lower($?::text)) > 0", (query.q,))
    if query.dept_code is not None:
        where += Sql(" AND u.dept_code = $?", (query.dept_code,))
    return where


async def list_accounts(pool, query: AccountQuery, asker: Asker) -> AccountListResponse:
    """요청자가 바꿀 수 있는 역할의 사람만."""
    roles = asker.roles
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        may = asker.reach(await _chiefs(conn))
        if not may.take:
            raise not_allowed()
        where = _matching(query, may)
        sql, args = render(COUNT_SQL, where=where)
        total = await conn.fetchval(sql, *args)
        if query.cursor is not None:
            # 보이지 않는 사람의 번호는 없는 번호와 같음: 아니면 그 이름이 어디쯤인지 알려 줌. 거르기는 안 봄: 쪽 사이에 그 사람의 역할이나 부서가 바뀌어도 이어 읽게
            where += Sql(" AND (u.name, u.user_id) > (SELECT c.name, c.user_id FROM user_account c WHERE c.user_id = $? AND ", (query.cursor,)) + _shown(may, "c") + Sql(")")
        sql, args = render(LIST_SQL, where=where, fetch_size=query.limit + 1)
        rows = await conn.fetch(sql, *args)
    page = rows[:query.limit]
    return AccountListResponse(
        total=total, assignable_roles=[AssignableRole(role=key, name=roles.name_of(key)) for key in _in_order(roles) if key in may.give],
        accounts=[_item(row, roles) for row in page], next_cursor=page[-1]["user_id"] if len(rows) > len(page) else None)


async def _reach_now(conn, ctx: AuthContext, roles: RolesPolicy) -> Reach:
    """기다린 뒤의 요청자와 설정으로 다시 셈."""
    actor = await current_actor(conn, ctx)
    if actor is None:
        return NOBODY
    return reach(actor, roles, await read_policy(conn, "account_permissions"), chiefs=await _chiefs(conn))


async def _check_role_exists(conn, role: str, roles: RolesPolicy) -> None:
    if role not in roles.roles or not await conn.fetchval("SELECT EXISTS (SELECT FROM account_role WHERE role_id = $1)", role.lower()):
        raise ApiError(422, "VALIDATION_FAILED", f"role: '{role}' 은(는) 없는 역할입니다.", {"field": "role"})


async def _check_kept(conn, ctx: AuthContext, row, after: str) -> None:
    """허락된 사람에게도 막는 것: 스스로 올리기, 고칠 사람이 아무도 남지 않는 것, 겸직이 있는 시스템 관리자(25차 36줄). 회사가 바꿀 수 없음."""
    before = row["role"].upper()
    if row["user_id"] == ctx.user_id:
        raise _conflict("OWN_ROLE", "자기 역할은 다른 사람이 바꿔야 합니다.")
    if before in SOLE_HOLDERS and await _holders(conn, before) <= 1:
        raise _conflict("LAST_HOLDER", "이 역할의 마지막 사람입니다. 다음 사람을 먼저 정해 주세요.")
    if row["extra_depts"] and after == ADMIN:
        raise _conflict("HAS_EXTRA_DEPTS", "겸직 부서가 있는 사람은 시스템 관리자가 될 수 없습니다. 겸직을 먼저 비워 주세요.")


async def _change(conn, target: UUID, body: RoleChangeRequest, caller: Caller) -> AccountItem:
    after = body.role
    await lock_accounts(conn)
    roles = await read_policy(conn, "roles")
    may = await _reach_now(conn, caller.ctx, roles)
    if not may.take:
        raise _Refused()
    row = await conn.fetchrow(TARGET_SQL, target)
    if row is None:
        raise ApiError(404, "NOT_FOUND", "승인된 계정을 찾을 수 없습니다.")
    await _check_role_exists(conn, after, roles)
    before = row["role"].upper()
    if not may.allows(before, after):
        raise _Refused(before)
    if before != after:
        await _check_kept(conn, caller.ctx, row, after)
        await conn.execute("UPDATE user_account SET role = $2 WHERE user_id = $1", target, after.lower())
        await audit.record(conn, "role_dept_change", caller.ctx.user_id, target, {
            "from_role": row["role"], "to_role": after.lower(), "reason": body.reason, "trace_id": caller.trace_id}, caller.ip)
    return _item({**row, "role": after}, roles)


async def change_role(pool, target: UUID, body: RoleChangeRequest, caller: Caller) -> AccountItem:
    masked_reason, _ = check_reason(body.reason, caller.pii_block)
    try:
        async with pool.acquire() as conn, conn.transaction():
            return await _change(conn, target, body.model_copy(update={"reason": masked_reason}), caller)
    except _Refused as stopped:
        raise refused(pool, caller, target, from_role=stopped.before, to_role=body.role) from None
