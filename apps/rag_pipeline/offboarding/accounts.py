"""퇴사자 폐기: 누구의 값을 지울지. 퇴사로 본 계정과 어디까지 했는지는 `offboarding_purge` 표에 남음(감사는 보관 분기가 지나면 DB 에서 떼어짐).

확실하지 않으면 고르지 않음: 되살아났거나, 까닭이 퇴사로 정한 값이 아니거나(휴직일 수 있음), 기다리는 날이 안 지난 계정.
이 모듈이 다루는 이메일 · 사번 · 로그인 아이디와 계정 번호는 로그 · 결과 · 표 어디에도 적지 않음.
"""
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from rag_pipeline.offboarding.values import is_certain
from rag_shared.audit import AccountEvent
from rag_shared.policy_settings.offboarding_purge import OffboardingPurge

OPEN, DONE, REACTIVATED = "open", "done", "reactivated"
CHECKPOINT = "offboarding-purge"  # 이 설정이 켜진 것을 처음 본 때. 그 앞의 퇴사자는 `--since` 로만

RECORDS_SQL = "SELECT user_id, deactivated_at, scanned_through, state, searched, left_ids FROM offboarding_purge"
STATUS_SQL = "SELECT user_id, status FROM user_account WHERE user_id = ANY($1::uuid[])"
VALUES_SQL = "SELECT user_id, login_id, email, employee_no FROM user_account WHERE user_id = ANY($1::uuid[]) AND status = 'inactive'"
# 고른 계정이 아닌 누구라도 가진 값(재입사 · 이메일 재사용 · 휴직 중인 사람), 또는 문서 번호와 같은 값
TAKEN_SQL = """
SELECT lower(btrim(held.value)) AS value FROM user_account u, unnest(ARRAY[u.login_id, u.email, u.employee_no]) AS held(value)
WHERE u.user_id <> ALL($1::uuid[]) AND lower(btrim(held.value)) = ANY($2::text[])
UNION SELECT lower(doc_id) FROM document WHERE lower(doc_id) = ANY($2::text[])
"""
STARTED_SQL = "SELECT (metadata_json->>'enabled_since')::timestamptz FROM pipeline_checkpoint WHERE pipeline_name = $1"
# 끄면 비우고, 다시 켜면 그때부터: 꺼 둔 동안의 퇴사자를 한꺼번에 지우지 않음
START_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, jsonb_build_object('enabled_since', $2::timestamptz))
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""
STOP_SQL = "UPDATE offboarding_purge SET state = 'reactivated' WHERE user_id = ANY($1::uuid[])"
# 다시 퇴사했거나 찾을 값이 늘었으면 처음부터 다시 훑음
BEGIN_SQL = """
INSERT INTO offboarding_purge AS p (user_id, deactivated_at, searched) VALUES ($1, $2, $3)
ON CONFLICT (user_id) DO UPDATE SET
    scanned_through = CASE WHEN p.deactivated_at = $2 AND p.searched @> $3 AND p.state <> 'reactivated' THEN p.scanned_through END,
    state = CASE WHEN p.deactivated_at = $2 AND p.searched @> $3 AND p.state <> 'reactivated' THEN p.state ELSE 'open' END,
    deactivated_at = $2, searched = $3
"""
SAVE_SQL = """
UPDATE offboarding_purge SET scanned_through = greatest(scanned_through, $2), left_ids = $3 WHERE user_id = ANY($1::uuid[])
"""
FINISH_SQL = """
UPDATE offboarding_purge SET state = $2::text, first_done_at = CASE WHEN $2::text = 'done' THEN coalesce(first_done_at, now()) ELSE first_done_at END
WHERE user_id = ANY($1::uuid[])
"""


@dataclass(frozen=True)
class Rule:
    """이번 실행이 퇴사로 볼 것."""
    reasons: Collection[str]
    since: datetime  # 이때부터 막힌 계정
    until: datetime  # 이때까지 막힌 계정(기다리는 날)

    @classmethod
    def of(cls, policy: OffboardingPurge, since: datetime, now: datetime) -> "Rule":
        return cls(policy.reasons, since, now - timedelta(days=policy.wait_days))


@dataclass
class Chosen:
    ready: dict[UUID, datetime] = field(default_factory=dict)  # 계정 → 막힌 시각
    stopped: list[UUID] = field(default_factory=list)  # 기록이 있지만 되살아났거나 다시 살펴야 하는 계정
    unlisted: int = 0  # 까닭이 퇴사로 정한 값이 아닌 계정


def choose(records: Mapping[UUID, Mapping], events: Iterable[AccountEvent], statuses: Mapping[UUID, str], rule: Rule) -> Chosen:
    """`events` 는 계정마다 마지막으로 막거나 되살린 감사 하나."""
    chosen, last = Chosen(), {event.user_id: event for event in events}
    going = {user: record["deactivated_at"] for user, record in records.items() if record["state"] != REACTIVATED}
    for user in dict.fromkeys((*going, *last)):
        at = _left_at(going.get(user), last.get(user), rule, chosen) if statuses.get(user) == "inactive" else None
        if at is not None:
            chosen.ready[user] = at
        elif user in going:
            chosen.stopped.append(user)
    return chosen


def _left_at(recorded: datetime | None, event: AccountEvent | None, rule: Rule, chosen: Chosen) -> datetime | None:
    """퇴사로 볼 시각. 기록한 뒤에 다른 일이 있었으면 그 일로 다시 살핌."""
    if event is None:
        return recorded
    if recorded is not None and event.at <= recorded:
        return recorded
    return event.at if _left(event, rule, chosen) else None


def _left(event: AccountEvent, rule: Rule, chosen: Chosen) -> bool:
    if event.action != "deactivate" or event.at < rule.since:
        return False
    if event.reason not in rule.reasons:
        chosen.unlisted += 1
        return False
    return event.at <= rule.until


@dataclass(frozen=True)
class Values:
    """찾을 값. `repr` 에 값을 내지 않음."""
    by_user: Mapping[UUID, Mapping[str, str]] = field(repr=False)  # 계정 → 칸 이름 → 값(소문자)
    held: int  # 흔한 낱말이거나 다른 사람이 쓰고 있어 찾지 않는 값의 수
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


async def read_values(conn, users: Collection[UUID]) -> Values:
    accounts = {row["user_id"]: wanted(row) for row in await conn.fetch(VALUES_SQL, list(users))}
    everything = {value for values in accounts.values() for value in values.values()}
    taken = {row["value"] for row in await conn.fetch(TAKEN_SQL, list(accounts), sorted(everything))}
    usable = {user: {kind: v for kind, v in values.items() if is_certain(v) and v not in taken} for user, values in accounts.items()}
    held = sum(len(values) - len(usable[user]) for user, values in accounts.items())
    return Values(usable, held, frozenset(user for user, values in accounts.items() if values and len(values) == len(usable[user])))
