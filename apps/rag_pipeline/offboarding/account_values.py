"""퇴사자 폐기: 고른 계정의 이메일 · 사번 가운데 무엇을 찾을지. 다른 사람의 것일 수 있거나 흔한 글과 겹치는 값은 찾지 않음.

값과 계정 번호는 로그 · 결과 · 표 어디에도 적지 않음.
"""
import time
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from rag_pipeline.offboarding.accounts import RECORDS_SQL
from rag_pipeline.offboarding.items import TEXTS_SQL
from rag_pipeline.offboarding.values import Finder, is_certain
from rag_shared.account_state import deactivated
from rag_shared.audit import EVER, last_account_events
from rag_shared.offboarding import Leave, last_leave

VALUES_SQL = f"SELECT u.user_id, u.login_id, u.email, u.employee_no FROM user_account u WHERE u.user_id = ANY($1::uuid[]) AND {deactivated('u')}"
# 고른 계정이 아닌데 같은 값을 가진 사람(재입사 · 이메일 재사용 · 휴직 중인 사람)
HOLDERS_SQL = """
SELECT DISTINCT lower(btrim(held.value)) AS value, u.user_id, u.status FROM user_account u, unnest(ARRAY[u.login_id, u.email, u.employee_no]) AS held(value)
WHERE u.user_id <> ALL($1::uuid[]) AND lower(btrim(held.value)) = ANY($2::text[])
"""
DOC_IDS_SQL = "SELECT DISTINCT lower(doc_id) FROM document WHERE lower(doc_id) = ANY($1::text[])"
ACTIVE = ""  # 막히지 않은 사람이 가진 값의 표시. 까닭으로는 쓰이지 않음(설정이 빈 글을 받지 않음)


@dataclass(frozen=True)
class Targets:
    """지울 계정과, 같은 값을 가진 다른 계정도 퇴사로 볼 까닭."""
    leaves: Mapping[UUID, Leave]
    reasons: Collection[str]
    min_digits: int


@dataclass(frozen=True)
class Values:
    """찾을 값. `repr` 에 값을 내지 않음."""
    by_user: Mapping[UUID, Mapping[str, str]] = field(repr=False)  # 계정 → 칸 이름 → 값(소문자)
    held: int  # 흔한 글과 겹치거나 다른 사람의 것일 수 있어 찾지 않는 값의 수
    whole: frozenset[UUID]  # 가진 값을 모두 찾는 계정. 이 계정만 끝날 수 있음

    @property
    def users(self) -> list[UUID]:
        """찾을 값이 있는 계정."""
        return [user for user, values in self.by_user.items() if values]

    @property
    def all(self) -> frozenset[str]:
        return frozenset(value for values in self.by_user.values() for value in values.values())


def wanted(account: Mapping[str, str | None]) -> dict[str, str]:
    """이메일 · 사번, 이메일이 없으면 로그인 아이디도(17차 60줄)."""
    found = {kind: (account[kind] or "").strip().lower() for kind in ("email", "employee_no", "login_id")}
    if found["email"]:
        del found["login_id"]
    return {kind: value for kind, value in found.items() if value}


async def _other_reasons(conn, users: Collection[UUID], values: Collection[str]) -> dict[str, set[str | None]]:
    """값 → 그 값을 가진 다른 계정들의 마지막 까닭. 까닭을 모르면 `None`."""
    holders = await conn.fetch(HOLDERS_SQL, list(users), sorted(values))
    closed = {row["user_id"] for row in holders if row["status"] == "inactive"}
    events, records = {}, {}
    if closed:
        events = {event.user_id: event for event in await last_account_events(conn, EVER, closed)}
        records = {row["user_id"]: row for row in await conn.fetch(RECORDS_SQL)}
    reasons = defaultdict(set)
    for row in holders:
        user = row["user_id"]
        reasons[row["value"]].add(_last_reason(events.get(user), records.get(user)) if user in closed else ACTIVE)
    return reasons


def _last_reason(event, record: Mapping | None) -> str | None:
    leave = last_leave(event, record)
    return leave.reason if leave else None


async def _moved(conn, leaves: Mapping[UUID, Leave]) -> set[UUID]:
    """고른 때보다 뒤에 막거나 되살린 감사가 있는 계정: 그사이 까닭을 고쳤으면(휴직이었음 · 퇴사로 다시 셈) 이번에 지우지 않음. 사람이 짚은 계정도 같음."""
    since = min((leave.at for leave in leaves.values()), default=EVER)
    return {event.user_id for event in await last_account_events(conn, since, leaves) if event.at > leaves[event.user_id].at}


async def read_values(conn, targets: Targets) -> Values:
    """지우기 직전마다 다시 부름(`jobs/offboarding.py` 의 `unchanged`). 되돌릴 수 없으므로 달라진 것이 있으면 멈춤."""
    moved = await _moved(conn, targets.leaves)
    accounts = {row["user_id"]: wanted(row) for row in await conn.fetch(VALUES_SQL, [user for user in targets.leaves if user not in moved])}
    everything = {value for values in accounts.values() for value in values.values()}
    doc_ids = {row[0] for row in await conn.fetch(DOC_IDS_SQL, sorted(everything))}
    others = await _other_reasons(conn, accounts, everything)

    def usable(user: UUID, value: str) -> bool:
        if value in doc_ids or not is_certain(value, targets.min_digits):
            return False
        reasons = others.get(value, set())
        if targets.leaves[user].by_hand:  # 막힌 계정이 가진 것은 사람이 보고 짚은 것
            return ACTIVE not in reasons
        return reasons <= set(targets.reasons)

    found = {user: {kind: value for kind, value in values.items() if usable(user, value)} for user, values in accounts.items()}
    held = sum(len(values) - len(found[user]) for user, values in accounts.items())
    return Values(found, held, frozenset(user for user, values in accounts.items() if values and len(values) == len(found[user])))


_REACTIVATED_SQL = "SELECT EXISTS (SELECT FROM offboarding_purge WHERE user_id = ANY($1::uuid[]) AND state = 'reactivated')"


async def still_eligible(conn, targets: Targets, values: Values) -> bool:
    """쓰기 직전(계정 잠금 안) 대상 자격과 퇴사 이력이 그대로인지: 되살아나거나 새 이력이 생기면 False."""
    if await read_values(conn, targets) != values:
        return False
    users = list(targets.leaves)
    if await conn.fetchval(_REACTIVATED_SQL, users):
        return False
    earliest = min(leave.at for leave in targets.leaves.values())
    events = {event.user_id: event for event in await last_account_events(conn, earliest, users)}
    return not any(user in events and events[user].at > leave.at for user, leave in targets.leaves.items())


async def count_documents(conn, values: Values, deadline: float) -> dict[UUID, dict[str, datetime]]:
    """사람마다 그 값이 DB 의 글에 있는 문서와, 그런 판을 마지막으로 만든 때. `deadline`(time.monotonic)이 지나면 그만둠."""
    finder, found = Finder(values.all), {user: {} for user in values.by_user}
    if not values.all:
        return found
    async with conn.transaction(readonly=True):
        async for doc_id, created_at, *texts in conn.cursor(TEXTS_SQL, prefetch=20):
            _in_time(deadline)
            here = finder.values(*texts)
            _add(found, [user for user, mine in values.by_user.items() if not here.isdisjoint(mine.values())], doc_id, created_at)
    return found


def _in_time(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError


def _add(found: dict[UUID, dict[str, datetime]], users: Collection[UUID], doc_id: str, at: datetime) -> None:
    for user in users:
        found[user][doc_id] = max(at, found[user].get(doc_id, at))
