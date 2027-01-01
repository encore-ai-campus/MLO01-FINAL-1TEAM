"""한 계정의 역할 · 이용 종료일 · 바로 끄기 · 되살리기. 잠금 · 감사 · 막힌 것의 기록은 틀(`frame.change`)이 하고, 여기는 일마다의 판정 함수와 부르는 자리다."""
from dataclasses import replace
from datetime import date
from typing import Any

from rag_api.accounts.contracts import AccountItem, DeactivateRequest, EndDateRequest, ReactivateRequest, RoleChangeRequest
from rag_api.accounts.frame import Asked, Edit, Locked, Refused, change, check_may, check_other, invalid, keep_one, maybe_managed
from rag_api.documents.admin.common import _conflict
from rag_shared.account_state import check_temporarily_locked, has_grants, try_lock_offboarding_user_xact
from rag_shared.current_version import today_kst
from rag_shared.offboarding import closing_reason
from rag_shared.policy import ADMIN
from rag_shared.policy_settings.offboarding_purge import Cause
from rag_shared.policy_settings.roles import RolesPolicy

ROLE_SQL = "UPDATE user_account SET role = $2 WHERE user_id = $1"
END_DATE_SQL = "UPDATE user_account SET access_end_date = $2 WHERE user_id = $1"
HAS_GRANTS_SQL = f"SELECT {has_grants('u')} FROM user_account u WHERE u.user_id = $1"
DEACTIVATE_SQL = "UPDATE user_account SET status = 'inactive' WHERE user_id = $1"
# 전사 관리자가 한 명인 회사(기본)에서 그 계정이 샜을 때: 끄면 시스템 관리자가 다음 전사 관리자를 정하게 되므로 끄지 못함. 비밀번호가 바뀌면 로그인 모듈의 트리거가 세션을 끊음
ONLY_ONE = "이 역할의 다음 사람을 먼저 정해 주세요. 계정이 샜다면 비밀번호를 바꾸세요. 바꾸면 들어와 있는 로그인이 모두 끊깁니다."
REACTIVATE_SQL = "UPDATE user_account SET status = 'active', access_end_date = $2 WHERE user_id = $1"


async def _check_not_locked(locked: Locked, managed_conn: Any) -> None:
    lock_check = await check_temporarily_locked(locked.conn, [locked.row["user_id"]], managed_conn)
    if not lock_check.verified:
        raise _conflict("LOCK_STATE_UNVERIFIED", "일시 잠금 상태를 확인할 수 없어 계정 변경을 보류합니다.")
    if locked.row["user_id"] in lock_check.locked:
        raise _conflict("ACCOUNT_LOCKED", "일시 잠금된 계정은 잠금 해제 절차로만 변경할 수 있습니다.")


async def _check_not_purging(locked: Locked) -> None:
    if not await try_lock_offboarding_user_xact(locked.conn, locked.row["user_id"]):
        raise _conflict("PURGE_IN_PROGRESS", "퇴사자 정보 삭제가 진행 중입니다. 잠시 뒤 다시 시도해 주세요.")


# --- 역할 ------------------------------------------------------------------------------------------------------
async def _check_role_exists(conn, role: str, roles: RolesPolicy) -> None:
    if role not in roles.roles or not await conn.fetchval("SELECT EXISTS (SELECT FROM account_role WHERE role_id = $1)", role.lower()):
        raise invalid("role", f"'{role}' 은(는) 없는 역할입니다.")


async def _check_no_other_dept(locked: Locked) -> None:
    """시스템 관리자는 겸직도 한시 열람도 없음(25차 36줄)."""
    if locked.row["extra_depts"]:
        raise _conflict("HAS_EXTRA_DEPTS", "겸직 부서가 있는 사람은 시스템 관리자가 될 수 없습니다. 겸직을 먼저 비워 주세요.")
    if await locked.conn.fetchval(HAS_GRANTS_SQL, locked.row["user_id"]):
        raise _conflict("HAS_DEPT_GRANTS", "한시로 열린 부서가 있는 사람은 시스템 관리자가 될 수 없습니다. 먼저 거두어 주세요.")


async def _role(locked: Locked, after: str) -> Edit | None:
    await _check_role_exists(locked.conn, after, locked.roles)
    if not locked.may.allows(locked.role, after):
        raise Refused(locked.role)
    if after == locked.role:
        return None
    # 허락된 사람에게도 막는 것. 회사가 바꿀 수 없음
    if locked.own:
        raise _conflict("OWN_ROLE", "자기 역할은 다른 사람이 바꿔야 합니다.")
    if locked.row["usable"]:  # 이미 못 쓰는 사람이면 줄어드는 것이 없음
        await keep_one(locked)
    if locked.may.names_first(after) and locked.row["access_end_date"] is not None:  # 그날 뒤 다시 0명이 되어 이 길이 되풀이됨
        raise _conflict("HAS_END_DATE", "첫 전사 관리자는 이용 종료일이 없는 사람이어야 합니다. 종료일을 먼저 비워 주세요.")
    if after == ADMIN:
        await _check_no_other_dept(locked)
    return Edit(ROLE_SQL, (after.lower(),), "role_dept_change", {"from_role": locked.row["role"], "to_role": after.lower()})


async def change_role(asked: Asked, body: RoleChangeRequest) -> AccountItem:
    return await change(asked, body.reason, {"to_role": body.role.lower()}, lambda locked: _role(locked, body.role))


# --- 이용 종료일 -------------------------------------------------------------------------------------------------
def _written(day: date | None) -> str | None:
    return day and day.isoformat()


def _sooner(after: date | None, before: date | None) -> bool:
    """`after` 가 앞당긴 날인지. None 은 끝이 없음."""
    if after is None:
        return False
    return before is None or after < before


async def _end_date(locked: Locked, after: date | None) -> Edit | None:
    check_may(locked)
    before = locked.row["access_end_date"]
    if after == before:
        return None
    check_other(locked)
    if _sooner(after, before):  # 늦추거나 비우는 것은 혼자 남은 사람에게도 됨
        await keep_one(locked)
    return Edit(END_DATE_SQL, (after,), "role_dept_change", {"from_access_end_date": _written(before), "to_access_end_date": _written(after)})


async def set_end_date(asked: Asked, body: EndDateRequest) -> AccountItem:
    """만료 전 계정만. 종료일이 지났어도 새벽 작업이 끄기 전이면 고칠 수 있음."""
    after = body.access_end_date
    return await change(asked, body.reason, {"to_access_end_date": _written(after)}, lambda locked: _end_date(locked, after))


# --- 바로 끄기 ---------------------------------------------------------------------------------------------------
async def _deactivation(locked: Locked, cause: Cause, managed_conn: Any = None) -> Edit | None:
    """감사의 `reason` 은 고른 값이고(새벽 작업이 남기는 줄과 폐기가 그 칸을 값으로 읽음) 적은 글은 `note`. 이미 꺼진 계정은 까닭만 고침: 폐기는 마지막 줄을 보므로
    퇴사로 잘못 끈 사람은 안 지워지고, 퇴사로 고치면 고친 날부터 기다림. 다시 켰다가 끌 필요가 없음."""
    check_may(locked)
    detail = {"reason": cause, "note": locked.reason}
    if locked.row["status"] != "active":
        await _check_not_locked(locked, managed_conn)
        if await closing_reason(locked.conn, locked.row["user_id"]) == cause:
            return None
        await _check_not_purging(locked)
        return Edit(None, (), "deactivate", detail)
    check_other(locked)
    if locked.row["usable"]:
        await keep_one(locked, ONLY_ONE)
    return Edit(DEACTIVATE_SQL, (), "deactivate", detail)


async def deactivate(asked: Asked, body: DeactivateRequest, managed_pool: Any = None) -> AccountItem:
    """종료일 · 역할 · 겸직 · 한시 열람은 그대로 둠: 되살리면 함께 돌아옴. 다음 요청부터 막히고(`account_state`), 로그인은 로그인 모듈의 트리거가 같은 트랜잭션에서 끊음."""
    async with maybe_managed(managed_pool) as mconn:
        return await change(replace(asked, managed_conn=mconn), body.reason, {"cause": body.cause}, lambda locked: _deactivation(locked, body.cause, mconn))


# --- 되살리기 ----------------------------------------------------------------------------------------------------
async def _reactivation(locked: Locked, last_day: date | None, managed_conn: Any = None) -> Edit:
    check_may(locked)
    if last_day is not None and last_day < today_kst():  # 되살리자마자 다시 막힘
        raise invalid("access_end_date", "오늘이나 그 뒤여야 합니다.")
    await _check_not_locked(locked, managed_conn)
    await _check_not_purging(locked)
    return Edit(REACTIVATE_SQL, (last_day,), "reactivate", {"access_end_date": _written(last_day)})


async def reactivate(asked: Asked, body: ReactivateRequest, managed_pool: Any = None) -> AccountItem:
    """꺼진 계정만. 사람이 늘기만 하는 일이라 마지막 사람은 볼 것이 없고, 꺼진 사람은 요청자가 될 수 없어 자기 계정도 볼 것이 없음."""
    last_day = body.access_end_date
    async with maybe_managed(managed_pool) as mconn:
        return await change(replace(asked, managed_conn=mconn), body.reason, {"to_access_end_date": _written(last_day)}, lambda locked: _reactivation(locked, last_day, mconn))
