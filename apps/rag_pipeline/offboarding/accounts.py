"""퇴사자 폐기: 누구의 값을 지울지. 퇴사로 본 계정과 어디까지 했는지는 `offboarding_purge` 표에 남음(감사는 보관 분기가 지나면 DB 에서 떼어짐).

확실하지 않으면 고르지 않음: 되살아났거나, 까닭이 퇴사로 정한 값이 아니거나(휴직일 수 있음), 기다리는 날이 안 지난 계정.
표에 있는 사람도 밤마다 지금 설정으로 다시 판정함. 사람이 짚은 계정(`--account`)은 막혀 있는지만 봄. 계정 번호는 로그 · 결과에 적지 않음.
"""
from argparse import ArgumentTypeError
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from uuid import UUID

from rag_pipeline.jobs import job_lock
from rag_pipeline.reservation_locks import RECONCILE_LOCK
from rag_shared.audit import AccountEvent
from rag_shared.current_version import KST
from rag_shared.policy_settings.offboarding_purge import OffboardingPurge

OPEN, DONE, REACTIVATED = "open", "done", "reactivated"
WAITING, STOPPED, TOO_MANY = "waiting", "stopped", "too_many"  # 기다리는 날이 안 지남 · 지금 설정에 맞지 않음 · 값이 든 문서가 너무 많음
CHECKPOINT = "offboarding-purge"  # 이 설정이 켜진 것을 처음 본 때. 그 앞의 퇴사자는 `--since` 로만

RECORDS_SQL = """
SELECT user_id, deactivated_at, reason, by_hand, state, searched, left_ids, checked_ids, purged_docs, removed_originals, seen_until, lap_from, lap_at, lap_id FROM offboarding_purge
"""
STATUS_SQL = "SELECT user_id, status FROM user_account WHERE user_id = ANY($1::uuid[])"
STARTED_SQL = "SELECT (metadata_json->>'enabled_since')::timestamptz FROM pipeline_checkpoint WHERE pipeline_name = $1"
# 끄면 비우고, 다시 켜면 그때부터: 꺼 둔 동안의 퇴사자를 한꺼번에 지우지 않음
START_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, jsonb_build_object('enabled_since', $2::timestamptz))
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""
STATE_SQL = "UPDATE offboarding_purge SET state = $2 WHERE user_id = ANY($1::uuid[])"
# 훑지 않고 적어만 둠(waiting · too_many). 다시 퇴사한 것이면 찾은 칸을 비워, 시작할 때 처음부터 훑게 함
HOLD_SQL = """
INSERT INTO offboarding_purge AS p (user_id, deactivated_at, reason, by_hand, state) VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (user_id) DO UPDATE SET deactivated_at = $2, reason = $3, by_hand = $4, state = $5,
    searched = CASE WHEN p.deactivated_at = $2 AND p.state <> 'reactivated' THEN p.searched ELSE '{}' END
"""
# 다시 퇴사했거나 찾을 값이 늘었으면 처음부터 다시 훑음. 사람이 같은 계정을 다시 짚은 것은 하던 자리에서, 지운 문서 수는 0 부터
_SAME = "(p.deactivated_at = $2 OR p.by_hand AND $4) AND p.searched @> $5 AND p.state <> 'reactivated'"
BEGIN_SQL = f"""
INSERT INTO offboarding_purge AS p (user_id, deactivated_at, reason, by_hand, searched) VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (user_id) DO UPDATE SET
    state = CASE WHEN {_SAME} AND p.state = 'done' THEN 'done' ELSE 'open' END,
    seen_until = CASE WHEN {_SAME} THEN p.seen_until END, lap_from = CASE WHEN {_SAME} THEN p.lap_from END,
    lap_at = CASE WHEN {_SAME} THEN p.lap_at END, lap_id = CASE WHEN {_SAME} THEN p.lap_id END,
    purged_docs = CASE WHEN $4 AND p.deactivated_at <> $2 THEN '{{}}' ELSE p.purged_docs END,
    deactivated_at = $2, reason = $3, by_hand = $4, searched = $5
"""
PERSON_SQL = "UPDATE offboarding_purge SET left_ids = $2, purged_docs = $3 WHERE user_id = $1"
# 저장소에 다시 넣은 원본을 다음 폐기가 읽게 함: 훑는 사람은 그것만, 멈춘 사람은 이어 할 때 처음부터(찾은 칸을 비움)
LOOK_AGAIN_SQL = """
UPDATE offboarding_purge p SET left_ids = CASE WHEN p.state IN ('open', 'done') THEN p.left_ids || items.ids ELSE p.left_ids END,
    searched = CASE WHEN p.state IN ('open', 'done') THEN p.searched ELSE '{}' END
FROM (SELECT array_agg(coalesce(v.version_id, i.intake_id)) AS ids
      FROM document_intake i LEFT JOIN document_version v ON v.source_intake_id = i.intake_id
      JOIN unnest($1::text[], $2::text[]) AS o(lineage, version) ON i.doc_lineage_key = o.lineage AND i.object_version_id = o.version
      WHERE i.kind = 'ingest') items
"""
HAS_TABLE_SQL = "SELECT to_regclass('public.offboarding_purge') IS NOT NULL"
REDACTED_SQL = """
SELECT i.doc_lineage_key, i.object_version_id FROM document_version v JOIN document_intake i ON i.intake_id = v.source_intake_id
WHERE v.pii_purged_at IS NOT NULL AND i.kind = 'ingest' AND i.object_version_id IS NOT NULL
"""
REMOVED_SQL = """
SELECT i.doc_lineage_key, i.object_version_id FROM document_intake i
WHERE i.object_version_id IS NOT NULL AND i.intake_id IN (SELECT unnest(removed_originals) FROM offboarding_purge)
"""
LAP_SQL = "UPDATE offboarding_purge SET lap_from = $2, lap_at = $3, lap_id = $4 WHERE user_id = ANY($1::uuid[])"
LAP_END_SQL = "UPDATE offboarding_purge SET seen_until = $2, lap_from = NULL, lap_at = NULL, lap_id = NULL WHERE user_id = ANY($1::uuid[])"
FINISH_SQL = """
UPDATE offboarding_purge SET state = $2::text, first_done_at = CASE WHEN $2::text = 'done' THEN coalesce(first_done_at, now()) ELSE first_done_at END
WHERE user_id = ANY($1::uuid[])
"""


@dataclass(frozen=True)
class Rule:
    """이번 실행이 퇴사로 볼 것."""
    policy: OffboardingPurge
    since: datetime  # 이때부터 막힌 계정
    today: date  # 한국 날짜

    @classmethod
    def of(cls, policy: OffboardingPurge, since: datetime, now: datetime) -> "Rule":
        return cls(policy, since, now.astimezone(KST).date())


@dataclass(frozen=True)
class Leave:
    """계정이 막힌 일 하나. 사람이 짚은 계정이면 `at` 은 짚은 때이고 까닭은 보지 않음."""
    at: datetime
    reason: str | None = None
    by_hand: bool = False


@dataclass
class Chosen:
    ready: dict[UUID, Leave] = field(default_factory=dict)
    waiting: dict[UUID, Leave] = field(default_factory=dict)
    stopped: list[UUID] = field(default_factory=list)  # 기록이 있지만 까닭이 이제 설정에 없음
    back: list[UUID] = field(default_factory=list)  # 기록이 있지만 되살아났거나, 그 뒤에 다른 까닭으로 막힘
    unlisted: int = 0  # 까닭이 퇴사로 정한 값이 아닌 계정


def account_number(text: str) -> UUID:
    """명령이 받는 계정 번호."""
    try:
        return UUID(text)
    except ValueError:  # 이메일을 적었을 수 있어 글을 되풀이하지 않음
        raise ArgumentTypeError("계정 번호(user_id)여야 합니다") from None


def recorded_leave(record: Mapping | None) -> Leave | None:
    if record is None or record["state"] == REACTIVATED:
        return None
    return Leave(record["deactivated_at"], record["reason"], record["by_hand"])


def later_event(event: AccountEvent | None, record: Mapping | None) -> AccountEvent | None:
    """기록한 뒤에 있은 일."""
    if event is None or record is None:
        return event
    return event if event.at > record["deactivated_at"] else None


def choose(records: Mapping[UUID, Mapping], events: Iterable[AccountEvent], statuses: Mapping[UUID, str], rule: Rule) -> Chosen:
    """`events` 는 계정마다 마지막으로 막거나 되살린 감사 하나."""
    chosen, last = Chosen(), {event.user_id: event for event in events}
    for user in dict.fromkeys((*records, *last)):
        recorded = recorded_leave(records.get(user))
        leave = _leave(recorded, later_event(last.get(user), records.get(user)), rule, chosen) if statuses.get(user) == "inactive" else None
        if leave is not None:
            _place(user, leave, rule, chosen)
        elif recorded is not None:
            chosen.back.append(user)
    return chosen


def _leave(recorded: Leave | None, event: AccountEvent | None, rule: Rule, chosen: Chosen) -> Leave | None:
    """퇴사로 볼 일. 기록한 뒤에 다른 일이 있었으면 그 일로 다시 살핌."""
    if event is None:
        return recorded
    if event.action != "deactivate" or event.at < rule.since:
        return None
    if event.reason not in rule.policy.reasons:
        chosen.unlisted += 1
        return None
    return Leave(event.at, event.reason)


def _place(user: UUID, leave: Leave, rule: Rule, chosen: Chosen) -> None:
    if leave.by_hand:
        chosen.ready[user] = leave
    elif (day := rule.policy.removal_on(leave.at, leave.reason)) is None:
        chosen.stopped.append(user)
    elif day > rule.today:
        chosen.waiting[user] = leave
    else:
        chosen.ready[user] = leave


async def purged_originals(conn) -> set[tuple[str, str]]:
    """폐기했거나 폐기하려고 표시한 원본의 (문서, 판 ID). 다시 있는 것으로 돌리지 않고, 저장소를 옮길 때 두고 감.
    판이 되지 않은 접수는 판의 표시(`pii_purged_at`)가 없어 폐기의 기록으로 앎. 그 표가 없는 DB(증분 20261229_01 앞)에서는 판의 표시만."""
    rows = await conn.fetch(REDACTED_SQL)
    if await conn.fetchval(HAS_TABLE_SQL):
        rows += await conn.fetch(REMOVED_SQL)
    return {tuple(row) for row in rows}


async def look_again(conn, originals: Collection[tuple[str, str]]) -> bool:
    """저장소에 다시 넣은 (문서, 판 ID)를 다음 폐기가 다시 보게 함: 글에는 없던 퇴사자의 값이 원본에 있을 수 있음.
    부르는 쪽 트랜잭션 안에서. 폐기가 도는 중이면 적은 것이 덮어써지므로 하지 않고 False."""
    if not await conn.fetchval(HAS_TABLE_SQL):
        return True
    if not await conn.fetchval("SELECT pg_try_advisory_xact_lock($1, hashtext($2))", RECONCILE_LOCK, job_lock("purge_offboarded")):
        return False
    await conn.execute(LOOK_AGAIN_SQL, *map(list, zip(*originals)))
    return True
