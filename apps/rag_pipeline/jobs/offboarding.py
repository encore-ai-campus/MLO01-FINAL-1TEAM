"""퇴사자 폐기 `purge_offboarded`(경계 계약 5.5, 계정 `rag_pipeline`): 퇴사한 사람의 이메일 · 사번을 DB 의 글 · 옛 조각 JSON · 원본에서 지움.

되돌릴 수 없으므로 확실하지 않으면 지우지 않고 건수로 알림. 처음 고른 계정은 모든 판과 접수를, 그다음 밤부터는 새로 생긴 것과 못 끝낸 것만 봄.
어디까지 봤는지는 `offboarding_purge` 에 적고, 끊기거나 시간이 다 되면 다음 실행이 그 자리에서 이어서 함.
출력과 로그에는 건수와 문서 번호만. 계정 번호 · 이메일 · 사번은 없음.
"""
import asyncio
import logging
import time
from argparse import ArgumentParser, ArgumentTypeError
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from uuid import UUID

from rag_pipeline.convert.errors import Limits
from rag_pipeline.jobs import JobConfigError, check_or_config_error, job_config, job_setting
from rag_pipeline.offboarding import accounts
from rag_pipeline.offboarding.account_values import Targets, Values, count_documents, read_values, still_eligible
from rag_pipeline.offboarding.accounts import Chosen, Rule, account_number, choose
from rag_pipeline.offboarding.embedding import Embedding
from rag_pipeline.offboarding.items import items_again
from rag_pipeline.offboarding.places import UNMARK_SQL, UNREMOVE_SQL, Places
from rag_pipeline.offboarding.values import Finder
from rag_pipeline.offboarding.walk import Person, Run, Stop
from rag_pipeline.storage import build_archive_store, build_original_remover, build_original_store
from rag_shared import audit
from rag_shared.account_state import is_usable, lock_accounts, lock_offboarding_users
from rag_shared.audit import last_account_events
from rag_shared.current_version import KST
from rag_shared.offboarding import Leave
from rag_shared.policy_settings.offboarding_purge import OffboardingPurge

log = logging.getLogger(__name__)

LONGEST_S = 6600.0
NIGHTLY_AT = clock_time(3)  # 새벽 묶음의 시각(batch_dags/schedule.py 의 NIGHTLY). 시각표가 부를 때는 회사가 정한 시각을 `--nightly-at` 으로 줌
# 묶음과 겹치지 않게 그 앞에 멈추고, 그 뒤 한동안은 시작하지 않음: 실패한 밤의 다시 하기가 묶음과 함께 돌지 않게
STOP_BEFORE, START_AFTER = timedelta(minutes=10), timedelta(minutes=30)
NIGHTLY, BY_HAND = "offboarding", "offboarding: account picked by hand"  # 감사의 사유 글
READY_SQL = """
SELECT to_regclass('public.offboarding_purge') IS NOT NULL
   AND EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'public.document_intake'::regclass AND attname = 'original_gone_at' AND NOT attisdropped)
   AND bool_and(has_column_privilege('public.user_account', name, 'SELECT')) FROM unnest(ARRAY['login_id', 'email', 'employee_no']) AS name
"""


def _day(text: str) -> datetime:
    try:
        return datetime.combine(date.fromisoformat(text), clock_time(), KST)
    except ValueError:
        raise ArgumentTypeError("YYYY-MM-DD 여야 합니다") from None


def _clock(text: str) -> clock_time:
    try:
        return datetime.strptime(text, "%H:%M").time()
    except ValueError:
        raise ArgumentTypeError("HH:MM 이어야 합니다") from None


def arguments(parser: ArgumentParser) -> None:
    who = parser.add_mutually_exclusive_group()
    who.add_argument("--since", type=_day, metavar="<YYYY-MM-DD>",
                     help="이 날(한국 시간)부터 막힌 계정도 고름. 적지 않으면 설정이 켜진 뒤의 퇴사자만. 먼저 --dry-run 으로 볼 것")
    who.add_argument("--account", type=account_number, action="append", metavar="<계정 번호>",
                     help="사람이 퇴사를 확인한 계정만 지움(여러 번 적을 수 있음). 막힌 계정이면 까닭 · 기다리는 날 · 문서 수를 보지 않음. 먼저 --dry-run 으로 볼 것")
    parser.add_argument("--by", type=account_number, metavar="<계정 번호>", help="--account 를 짚은 사람. 감사에 남음")
    parser.add_argument("--nightly-at", type=_clock, default=NIGHTLY_AT, metavar="<HH:MM>", help="새벽 묶음의 시각. 그 10분 앞에 멈추고 30분 뒤까지 시작하지 않음")
    parser.add_argument("--dry-run", action="store_true", help="아무것도 바꾸지 않고 지울 문서의 번호와 수만 알림")


@dataclass(frozen=True)
class _Order:
    """이번 실행: 회사 설정과 명령이 받은 인자."""
    policy: OffboardingPurge
    now: datetime
    since: datetime | None
    picked: Collection[UUID]
    by: UUID | None  # 짚은 사람
    nightly_at: clock_time
    dry_run: bool

    def targets(self, leaves: Mapping[UUID, Leave]) -> Targets:
        return Targets(leaves, self.policy.reasons, self.policy.min_digits)


def time_left(now: datetime, nightly_at: clock_time) -> float:
    """이번 실행이 쓸 수 있는 초."""
    local = now.astimezone(KST)
    bundles = [datetime.combine(local + timedelta(days=day), nightly_at, KST) for day in (-1, 0, 1)]
    if any(at - STOP_BEFORE <= local < at + START_AFTER for at in bundles):
        raise JobConfigError(f"새벽 묶음({nightly_at:%H:%M})의 10분 앞부터 30분 뒤까지는 시작하지 않습니다")
    return min(LONGEST_S, *((at - STOP_BEFORE - local).total_seconds() for at in bundles if at > local))


async def _enabled_since(conn, order: _Order) -> datetime:
    """설정이 켜진 것을 처음 본 때. 꺼져 있으면 비움."""
    started = await conn.fetchval(accounts.STARTED_SQL, accounts.CHECKPOINT)
    if not order.dry_run and order.policy.enabled != (started is not None):
        started = order.now if order.policy.enabled else None
        await conn.execute(accounts.START_SQL, accounts.CHECKPOINT, started)
    return started or order.now


async def _statuses(conn, users: Collection[UUID]) -> dict[UUID, str]:
    return {row["user_id"]: row["status"] for row in await conn.fetch(accounts.STATUS_SQL, list(users))}


async def _pick(conn, order: _Order) -> Chosen:
    """사람이 짚은 계정만."""
    if not (order.picked and order.by):
        raise JobConfigError("--account 와 --by 는 함께 적습니다")
    if not await is_usable(conn, order.by):
        raise JobConfigError("--account 를 짚은 사람(--by)은 활성 계정이고 이용 종료일이 지나지 않아야 합니다")
    statuses = await _statuses(conn, order.picked)
    if wrong := sum(statuses.get(user) != "inactive" for user in set(order.picked)):
        raise JobConfigError(f"--account 로 적은 계정 가운데 없거나 막히지 않은 것이 {wrong}개 있습니다")
    return Chosen(dict.fromkeys(order.picked, Leave(order.now, by_hand=True)))


async def _choose(conn, order: _Order, rule: Rule) -> Chosen:
    if order.picked or order.by:
        return await _pick(conn, order)
    records = {row["user_id"]: row for row in await conn.fetch(accounts.RECORDS_SQL)}
    events = await last_account_events(conn, min([rule.since, *(row["deactivated_at"] for row in records.values())]))
    return choose(records, events, await _statuses(conn, {*records, *(event.user_id for event in events)}), rule)


def _notice(count: int, event: str, message: str) -> None:
    if count:
        log.warning(message, count, extra={"event": f"offboarding.{event}"})


async def _hold(conn, leaves: Mapping[UUID, Leave], state: str) -> None:
    await conn.executemany(accounts.HOLD_SQL, [(user, leave.at, leave.reason, leave.by_hand, state) for user, leave in leaves.items()])


type _Documents = dict[UUID, dict[str, datetime]]


async def _begin(conn, targets: Targets, values: Values) -> None:
    await conn.executemany(accounts.BEGIN_SQL, [
        (user, leave.at, leave.reason, leave.by_hand, sorted(values.by_user.get(user, {}))) for user, leave in targets.leaves.items()])


async def _record_picks(conn, order: _Order, documents: _Documents) -> None:
    for user in dict.fromkeys(order.picked):
        await audit.record(conn, "offboarding_purge", order.by, user, {"via": "cli", "documents": len(documents.get(user, ()))}, None)


async def _without_shared_mailboxes(conn, order: _Order, chosen: Chosen, documents: _Documents) -> Targets:
    """값이 든 문서가 `max_documents` 를 넘는 사람을 뺌: 공용 메일함이면 그 주소가 든 모든 문서의 원본이 사라짐.
    이미 이 사람 때문에 지운 문서도 셈. 사람이 짚은 계정은 짚은 뒤에 만든 것만."""
    before = {} if order.picked else {row["user_id"]: row["purged_docs"] for row in await conn.fetch(accounts.RECORDS_SQL)}
    over = {}
    for user, leave in chosen.ready.items():
        new = {doc_id for doc_id, at in documents.get(user, {}).items() if not leave.by_hand or at > leave.at}
        count = len(new.union(before.get(user, ())))
        if count > order.policy.max_documents:
            over[user] = leave
            log.warning("한 사람의 값이 든 문서가 %d건이라 지우지 않음. 공용 메일함이 아니면 --account 로 짚음(표 offboarding_purge 의 too_many)", count,
                        extra={"event": "offboarding.too_many"})
    if not order.dry_run:
        await _hold(conn, over, accounts.TOO_MANY)
    return order.targets({user: leave for user, leave in chosen.ready.items() if user not in over})


async def _paused(conn, order: _Order, targets: Targets) -> set[UUID]:
    """멈춘 사람이 지우다 만 것(폐기한 판이거나 원본에 표시가 찍힘). 다른 사람의 밤이 건드리지 않고, 밤마다 알림."""
    rows = [row for row in await conn.fetch(accounts.RECORDS_SQL) if row["user_id"] not in targets.leaves]
    if order.picked:  # 이번에 보지 않을 뿐 멈추지 않은 사람은 뺌
        rows = [row for row in rows if row["state"] not in (accounts.OPEN, accounts.DONE)]
    left = [item for item in await items_again(conn, {item for row in rows for item in row["left_ids"]}) if item.redacted or item.marked]
    if left:
        docs = sorted({item.doc_id for item in left})
        log.warning("멈춘 계정 때문에 지우다 만 문서 %d건을 그대로 둠: %s", len(docs), ", ".join(docs[:20]), extra={"event": "offboarding.paused"})
    return {item.item_id for item in left}


async def _open_places(conn, order: _Order, targets: Targets, values: Values) -> Places:
    formats, cfg = await job_setting(conn, "upload_formats"), job_config()
    limits = Limits(formats.max_pages, formats.timeout_seconds, memory_bytes=cfg.convert_memory_mb << 20)

    async def unchanged() -> None:
        if not await still_eligible(conn, targets, values):
            log.warning("대상 계정이나 그 값을 쓰는 사람이 바뀌어 멈춤", extra={"event": "offboarding.accounts_changed"})
            raise Stop

    return Places(conn, Finder(values.all), build_original_store(cfg), build_archive_store(cfg), build_original_remover(cfg), limits,
                  Embedding(conn, cfg), unchanged, BY_HAND if order.picked else NIGHTLY, order.dry_run)


_REACTIVATED_REMOVALS_SQL = """
SELECT p.user_id, i.intake_id, i.doc_lineage_key, i.object_version_id
FROM offboarding_purge p, unnest(p.removed_originals) AS r(intake_id)
JOIN document_intake i ON i.intake_id = r.intake_id
WHERE p.user_id = ANY($1::uuid[]) AND i.object_version_id IS NOT NULL
"""


async def _has_original(store, row, timeout_s: float) -> bool:
    async with asyncio.timeout(timeout_s):
        return await asyncio.to_thread(store.has_version, row["doc_lineage_key"], row["object_version_id"])


async def _present_intakes(store, rows, timeout_s: float) -> list[UUID]:
    return [row["intake_id"] for row in rows if await _has_original(store, row, timeout_s)]


async def _no_originals(_user: UUID) -> list[UUID]:
    return []


async def _reconcile_user(conn, user: UUID, present_intakes: Collection[UUID], rule: Rule) -> None:
    async with conn.transaction():
        await lock_accounts(conn)
        status = await conn.fetchval("SELECT status FROM user_account WHERE user_id = $1", user)
        record = await conn.fetchrow(accounts.RECORDS_SQL + " WHERE user_id = $1", user)
        since = min(rule.since, record["deactivated_at"]) if record else rule.since
        events = await last_account_events(conn, since, [user])
        fresh_rule = Rule(await job_setting(conn, "offboarding_purge"), rule.since, rule.today)
        if accounts.is_target(record, events[0] if events else None, status, fresh_rule):
            return
        for intake_id in present_intakes:
            await conn.execute(UNREMOVE_SQL, [user], intake_id)
            await conn.execute(UNMARK_SQL, intake_id)
        await conn.execute(accounts.STATE_SQL, [user], accounts.REACTIVATED)


async def _reconcile_locked(conn, user: UUID, rule: Rule, check_present) -> None:
    async with lock_offboarding_users(conn, [user]):
        present = await check_present(user)
        await _reconcile_user(conn, user, present, rule)


async def _reconcile_with_store(conn, users: Collection[UUID], rows, rule: Rule) -> None:
    by_user: dict[UUID, list] = {}
    for row in rows:
        by_user.setdefault(row["user_id"], []).append(row)
    cfg = job_config()
    store = build_original_store(cfg)
    try:
        for user in users:
            await _reconcile_locked(conn, user, rule, lambda u: _present_intakes(store, by_user.get(u, ()), cfg.s3_io_timeout_s))
    finally:
        store.close()


async def _reconcile_reactivated(conn, users: Collection[UUID], rule: Rule) -> None:
    """중단 뒤 대상에서 빠진 계정의 원본 삭제 표시가 실제 저장소와 어긋나면 되돌리고 상태를 갱신함."""
    if not users:
        return
    rows = await conn.fetch(_REACTIVATED_REMOVALS_SQL, list(users))
    if not rows:
        for user in users:
            await _reconcile_locked(conn, user, rule, _no_originals)
        return
    await _reconcile_with_store(conn, users, rows, rule)


async def purge_offboarded(conn, tally, **asked) -> None:
    """`asked` 는 `arguments` 의 값. `done` 은 값을 지운 판과 접수의 수(`--dry-run` 이면 지울 것의 수), `remaining` 은 시간이 다 되어 보지 못한 수."""
    if not await conn.fetchval(READY_SQL):
        raise JobConfigError("증분 20261227_11 · 20261229_01 과 user_account 의 칸 읽기 권한(rag-v2.4.31.prepare.sql)이 있어야 합니다")
    policy, now = await job_setting(conn, "offboarding_purge"), await conn.fetchval("SELECT now()")
    order = _Order(policy, now, asked["since"], asked["account"] or (), asked["by"], asked["nightly_at"], asked["dry_run"])
    enabled_since = await _enabled_since(conn, order)
    rule = Rule.of(order.policy, order.since or enabled_since, order.now)
    chosen = await _choose(conn, order, rule)
    if not order.dry_run:  # 꺼 둔 동안에도: 되살아난 것을 놓치면 감사가 떼어진 뒤에 다시 고르게 됨
        await _reconcile_reactivated(conn, chosen.back, rule)
    if not policy.enabled and not order.dry_run:
        if order.picked:
            raise JobConfigError("퇴사자 폐기(offboarding_purge)가 꺼져 있습니다")
        log.info("퇴사자 폐기가 꺼져 있음", extra={"event": "offboarding.disabled"})
        return
    if not order.dry_run:
        await conn.execute(accounts.STATE_SQL, chosen.stopped, accounts.STOPPED)
        await _hold(conn, chosen.waiting, accounts.WAITING)
    _notice(chosen.unlisted, "unlisted", "까닭이 퇴사로 정한 값이 아니어서 지우지 않은 계정 %d명. 퇴사면 계정 화면에서 까닭을 퇴사로 고치거나, offboarding_purge 의 reasons 에 더하거나, --account 로 짚음")
    _notice(len(chosen.stopped), "stopped", "까닭이 이제 offboarding_purge 의 reasons 에 없어 멈춘 계정 %d명")
    await _purge(conn, tally, order, chosen)


async def _purge(conn, tally, order: _Order, chosen: Chosen) -> None:
    deadline = time.monotonic() + time_left(order.now, order.nightly_at)  # 세는 시간도 이 안
    try:
        documents = await count_documents(conn, await read_values(conn, order.targets(chosen.ready)), deadline)
    except TimeoutError:
        tally.failed += 1
        log.error("값이 든 문서를 세다가 시간이 다 되어 하나도 지우지 않음", extra={"event": "offboarding.count_too_long"})
        return
    targets = await _without_shared_mailboxes(conn, order, chosen, documents)
    values = await read_values(conn, targets)
    _notice(values.held, "held", "흔한 글과 겹치거나 다른 사람의 것일 수 있어 찾지 않은 값 %d개. 사람이 확인해야 함")
    held = await _paused(conn, order, targets)
    if not order.dry_run:
        async with conn.transaction():  # 지우기 앞에 표와 함께: 감사를 남기지 못하면 아무것도 지우지 않음
            await _record_picks(conn, order, documents)
            await _begin(conn, targets, values)
    log.info("폐기할 계정 %d명", len(values.users), extra={"event": "offboarding.accounts"})
    if not values.users:
        return
    places = await _open_places(conn, order, targets, values)
    if places.remover is None and not order.dry_run:
        log.warning("판 삭제 전용 열쇠가 없어 원본은 지우지 못함", extra={"event": "offboarding.no_purge_key"})
    try:
        for store in filter(None, (places.original, places.archive)):
            await check_or_config_error(store)
        rows = {row["user_id"]: row for row in await conn.fetch(accounts.RECORDS_SQL)}
        places.removed = {intake for row in rows.values() for intake in row["removed_originals"]}
        people = {user: _person(rows.get(user), values.by_user[user], targets.leaves[user]) for user in values.users}
        # 찾을 값이 늘었으면 처음부터(`--dry-run` 은 표를 고치지 않아 여기서 가림)
        going = [rows[user] for user in people if user in rows and set(rows[user]["searched"]) >= set(values.by_user[user])]
        await _walk(Run(conn, places, people, going, held, order.policy.max_documents, tally, deadline), values)
    finally:
        places.close()


def _person(row: Mapping | None, found: Mapping[str, str], leave: Leave) -> Person:
    person = Person(frozenset(found.values()), picked_at=leave.at if leave.by_hand else None)
    if row is not None:
        person.left, person.checked, person.docs = set(row["left_ids"]), frozenset(row["checked_ids"]), set(row["purged_docs"])
        person.removed = frozenset(row["removed_originals"])
    return person


async def _walk(run: Run, values: Values) -> None:
    ended = await run.all()
    _notice(run.unread, "unread", "읽을 수 없어 값이 있는지 모르는 파일 %d개")
    _notice(run.places.partly_read, "partly_read", "메모 · 머리글처럼 글로 바꾸지 못한 부분이 있는 원본 %d개. 그 부분은 찾지 못함")
    _notice(run.gone, "gone", "저장소에 없다고 적혀 있어 읽지 못한 원본 %d개. 옛 저장소나 백업에 남아 있으면 사람이 지워야 함")
    _notice(run.unsure, "unsure_total", "줄이 나뉘어 남의 이메일일 수도 있어 지우지 않은 판과 접수 %d개. 사람이 확인해야 함(offboarding/README.md)")
    if run.places.dry_run or not ended:
        return
    done = [user for user, person in run.people.items() if user in values.whole and not person.left]
    await run.conn.execute(accounts.FINISH_SQL, done, accounts.DONE)
    await run.conn.execute(accounts.FINISH_SQL, [user for user in run.people if user not in done], accounts.OPEN)
