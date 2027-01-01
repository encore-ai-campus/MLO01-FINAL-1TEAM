"""다른 부서를 여는 일: 정한 날까지의 한시 열람(`user_dept_grant`, 23차 79 ~ 122줄)과 늘 여는 겸직(`extra_depts`, 23차 120줄, 25차 36 · 38줄). 틀은 `frame.change`.

한시 열람은 그 부서의 B급까지만 연다(판정은 `rag_shared.policy.document_view`). 줄은 지우지 않고 거둔 때와 거둔 사람을 적는다.
겸직은 역할에 따라 A급까지 연다. 그런 바꾸기를 누가 하는지는 틀이 본다. 일반 직원과 인사팀장의 겸직은 막지 않는다(12-27 사용자, 25차 39 · 40줄과 다름).
"""
from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from rag_api.accounts.contracts import AccountItem, DeptGrantRequest, ExtraDeptsRequest
from rag_api.accounts.frame import Asked, Edit, Locked, change, check_active, check_may, check_other, invalid, maybe_managed
from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import OptionalReasonRequest
from rag_api.documents.admin.common import _conflict
from rag_api.settings.departments import active_codes
from rag_shared.account_state import kept_grant, lock_auto_classify
from rag_shared.current_version import today_kst
from rag_shared.policy import ADMIN
from rag_shared.policy_settings import read_policy
from rag_shared.source_check import COMMON_DEPT

GRANT_SQL = "INSERT INTO user_dept_grant (user_id, grant_id, dept_code, valid_from, valid_until, reason, granted_by) VALUES ($1, $2, $3, $4, $5, $6, $7)"
REVOKE_SQL = "UPDATE user_dept_grant SET revoked_at = now(), revoked_by = $3 WHERE user_id = $1 AND grant_id = $2"
OVERLAPS_SQL = """
SELECT EXISTS (SELECT FROM user_dept_grant g WHERE g.user_id = $1 AND g.dept_code = $2 AND g.revoked_at IS NULL AND g.valid_from <= $4 AND g.valid_until >= $3)
"""
KEPT_SQL = f"SELECT g.grant_id FROM user_dept_grant g WHERE g.user_id = $1 AND g.dept_code = ANY($2::text[]) AND {kept_grant('g')} ORDER BY g.valid_from"
# 겸직이 된 부서의 한시 열람도 함께 거둠: 남겨 두면 겸직을 빼도 B급이 계속 보임
EXTRA_SQL = """
WITH taken_back AS (UPDATE user_dept_grant SET revoked_at = now(), revoked_by = $3 WHERE user_id = $1 AND grant_id = ANY($4::uuid[]))
UPDATE user_account SET extra_depts = $2 WHERE user_id = $1
"""
ONE_SQL = f"SELECT g.dept_code, g.valid_from, g.valid_until, coalesce({kept_grant('g')}, false) AS kept FROM user_dept_grant g WHERE g.user_id = $1 AND g.grant_id = $2"


def _not_for_the_administrator(locked: Locked) -> None:
    """25차 36줄. 회사가 바꿀 수 없음."""
    if locked.role == ADMIN:
        raise _conflict("SYSTEM_ADMIN", "시스템 관리자에게는 다른 부서를 열 수 없습니다.")


async def _check_real(conn, field: str, codes: list[str]) -> None:
    """있고 폐지되지 않은 업무 부서만. 전사 공통은 부서가 아님(서비스 기획서 v2.0 106줄)."""
    if not codes:
        return
    await lock_auto_classify(conn)
    active = await active_codes(conn, codes)
    for code in codes:
        if code not in active or code == COMMON_DEPT:
            raise invalid(field, f"'{code}' 은(는) 열 수 있는 부서가 아닙니다.")


async def _check_not_hold_dept(conn, depts: Collection[str]) -> None:
    if not depts:
        return
    await lock_auto_classify(conn)
    hold = (await read_policy(conn, "auto_classify")).hold_dept
    if hold and hold in depts:
        raise _conflict("HOLD_DEPT", "자동 분류 보류 부서에는 권한을 부여할 수 없습니다.")


# --- 한시 열람 ---------------------------------------------------------------------------------------------------
async def _days(conn, body: DeptGrantRequest) -> tuple[date, date]:
    today = today_kst()
    first, last = body.valid_from or today, body.valid_until
    if first < today:  # 열려 있지 않던 날을 열렸던 것으로 남기지 않게
        raise invalid("valid_from", "오늘이나 그 뒤여야 합니다.")
    if last < first:
        raise invalid("valid_until", "시작하는 날보다 앞설 수 없습니다.")
    limit = (await read_policy(conn, "dept_grants")).max_days
    if (last - first).days >= limit:
        raise invalid("valid_until", f"시작하는 날부터 {limit}일까지만 열 수 있습니다.")
    return first, last


def _audited(op: str, grant_id: UUID, grant: Mapping[str, Any]) -> dict[str, str]:
    """23차 118줄의 모양."""
    return {"op": op, "grant_id": str(grant_id), "dept_code": grant["dept_code"], "valid_from": grant["valid_from"].isoformat(), "valid_until": grant["valid_until"].isoformat()}


async def _granting(locked: Locked, body: DeptGrantRequest) -> Edit:
    check_active(locked)
    check_may(locked)
    check_other(locked)
    _not_for_the_administrator(locked)
    await _check_real(locked.conn, "dept_code", [body.dept_code])
    await _check_not_hold_dept(locked.conn, [body.dept_code])
    first, last = await _days(locked.conn, body)
    own = body.dept_code in (locked.row["dept_code"], *locked.row["extra_depts"])
    if own or await locked.conn.fetchval(OVERLAPS_SQL, locked.row["user_id"], body.dept_code, first, last):
        raise _conflict("ALREADY_OPEN", "이미 열려 있는 부서입니다. 기간을 바꾸려면 먼저 거두어 주세요.")
    grant_id = uuid4()
    return Edit(GRANT_SQL, (grant_id, body.dept_code, first, last, locked.reason, locked.actor), "role_dept_change",
                _audited("grant", grant_id, {"dept_code": body.dept_code, "valid_from": first, "valid_until": last}))


async def grant_dept(asked: Asked, body: DeptGrantRequest) -> AccountItem:
    wanted = {"op": "grant", "dept_code": body.dept_code, "valid_from": body.valid_from and body.valid_from.isoformat(), "valid_until": body.valid_until.isoformat()}
    return await change(asked, body.reason, wanted, lambda locked: _granting(locked, body))


async def _revoking(locked: Locked, grant_id: UUID) -> Edit | None:
    """꺼진 계정의 것도: 안 거두면 되살리는 순간 함께 열림."""
    check_may(locked)
    grant = await locked.conn.fetchrow(ONE_SQL, locked.row["user_id"], grant_id)
    if grant is None:
        raise ApiError(404, "NOT_FOUND", "이 계정의 한시 열람을 찾을 수 없습니다.")
    if not grant["kept"]:
        return None
    check_other(locked)
    return Edit(REVOKE_SQL, (grant_id, locked.actor), "role_dept_change", _audited("revoke", grant_id, grant))


async def revoke_dept(asked: Asked, grant_id: UUID, body: OptionalReasonRequest, managed_pool: Any = None) -> AccountItem:
    async with maybe_managed(managed_pool) as mconn:
        return await change(replace(asked, managed_conn=mconn), body.reason, {"op": "revoke", "grant_id": str(grant_id)}, lambda locked: _revoking(locked, grant_id))


# --- 겸직 -------------------------------------------------------------------------------------------------------
async def _extra_depts(locked: Locked, body: ExtraDeptsRequest) -> Edit | None:
    if body.add:  # 꺼진 계정에서는 빼기만
        check_active(locked)
    check_may(locked)
    if body.add:
        _not_for_the_administrator(locked)
    if not (body.add or body.remove) or set(body.add) & set(body.remove):
        raise invalid("add", "더하거나 뺄 부서를 적고, 한 부서는 한쪽에만 적어 주세요.")
    before = list(locked.row["extra_depts"])
    new = [code for code in dict.fromkeys(body.add) if code not in before]
    if locked.row["dept_code"] in new:
        raise invalid("add", "주 부서는 겸직에 넣을 수 없습니다.")
    if new and not locked.row["usable"]:  # 남이 종료일을 늦출 때 모르고 함께 열지 않게
        raise _conflict("ACCOUNT_EXPIRED", "이용 종료일이 지난 계정에는 겸직을 더할 수 없습니다. 종료일을 먼저 늦춰 주세요.")
    await _check_real(locked.conn, "add", new)
    await _check_not_hold_dept(locked.conn, new)
    after = [code for code in before if code not in body.remove] + new
    if after == before:
        return None
    check_other(locked)
    lent = [row["grant_id"] for row in await locked.conn.fetch(KEPT_SQL, locked.row["user_id"], new)]
    detail = {"from_extra_depts": before, "to_extra_depts": after, **({"revoked_grant_ids": [str(grant_id) for grant_id in lent]} if lent else {})}
    return Edit(EXTRA_SQL, (after, locked.actor, lent), "role_dept_change", detail)


async def set_extra_depts(asked: Asked, body: ExtraDeptsRequest, managed_pool: Any = None) -> AccountItem:
    async with maybe_managed(managed_pool) as mconn:
        return await change(replace(asked, managed_conn=mconn), body.reason, {"add": body.add, "remove": body.remove}, lambda locked: _extra_depts(locked, body))
