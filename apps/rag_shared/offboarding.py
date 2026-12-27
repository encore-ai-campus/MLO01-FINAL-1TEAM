"""퇴사자 폐기가 계정을 어떻게 보는지: 표 `offboarding_purge` 의 기록과 감사(`last_account_events`) 가운데 무엇이 그 계정이 막힌 일인지, 그래서 언제 지우는지.

폐기(`rag_pipeline.offboarding`)와 지우는 날을 알리는 계정 화면(`rag_api.accounts`)이 같이 쓴다: 따로 셈하면 알린 날보다 일찍 지우게 된다.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from rag_shared.audit import EVER, AccountEvent, last_account_events
from rag_shared.current_version import KST
from rag_shared.policy_settings.offboarding_purge import OffboardingPurge

DONE, REACTIVATED = "done", "reactivated"
# rag_app 은 이 다섯 칸만 읽음(증분 20261231_02)
RECORDED_SQL = "SELECT user_id, deactivated_at, reason, by_hand, state FROM offboarding_purge WHERE user_id = ANY($1::uuid[])"


@dataclass(frozen=True)
class Leave:
    """계정이 막힌 일 하나. 사람이 짚은 계정이면 `at` 은 짚은 때이고 까닭은 보지 않음."""
    at: datetime
    reason: str | None = None
    by_hand: bool = False


def recorded_leave(record: Mapping[str, Any] | None) -> Leave | None:
    if record is None or record["state"] == REACTIVATED:
        return None
    return Leave(record["deactivated_at"], record["reason"], record["by_hand"])


def later_event(event: AccountEvent | None, record: Mapping[str, Any] | None) -> AccountEvent | None:
    """기록한 뒤에 있은 일."""
    if event is None or record is None:
        return event
    return event if event.at > record["deactivated_at"] else None


def last_leave(event: AccountEvent | None, record: Mapping[str, Any] | None) -> Leave | None:
    """꺼진 계정이 마지막으로 막힌 일. 모르면 None. 감사가 먼저 보관으로 나갔으면 기록으로 앎."""
    if later := later_event(event, record):
        return Leave(later.at, later.reason) if later.action == "deactivate" else None
    return recorded_leave(record)


def removal_day(policy: OffboardingPurge, event: AccountEvent | None, record: Mapping[str, Any] | None) -> date | None:
    """꺼진 계정의 값을 지우는(지운) 날. 폐기를 꺼 두었으면 이미 끝낸 것만."""
    leave = last_leave(event, record)
    if leave is None:
        return None
    finished = leave == recorded_leave(record) and record["state"] == DONE
    if not (policy.enabled or finished):
        return None
    return leave.at.astimezone(KST).date() if leave.by_hand else policy.removal_on(leave.at, leave.reason)


async def removal_days(conn, policy: OffboardingPurge, events: Mapping[UUID, AccountEvent], closed: list[UUID]) -> dict[UUID, date | None]:
    """`closed` 는 꺼진 계정, `events` 는 계정마다 마지막으로 막거나 되살린 감사."""
    records = {row["user_id"]: row for row in await conn.fetch(RECORDED_SQL, closed)}
    return {user: removal_day(policy, events.get(user), records.get(user)) for user in closed}


async def closing_reason(conn, user_id: UUID) -> str | None:
    """꺼진 계정이 마지막으로 막힌 까닭. 모르거나 사람이 폐기로 짚은 계정이면 None."""
    event = next(iter(await last_account_events(conn, EVER, [user_id])), None)
    leave = last_leave(event, await conn.fetchrow(RECORDED_SQL, [user_id]))
    return leave and leave.reason
