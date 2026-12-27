"""퇴사자 폐기 `purge_offboarded`(경계 계약 5.5, 계정 `rag_pipeline`): 퇴사한 사람의 이메일 · 사번을 DB 의 글 · 옛 조각 JSON · 원본에서 지움.

되돌릴 수 없으므로 확실하지 않으면 지우지 않고 건수로 알림. 처음 고른 계정은 모든 판과 접수를, 그다음 밤부터는 새로 생긴 것과 못 끝낸 것만 봄.
어디까지 봤는지는 `offboarding_purge` 에 적고, 끊기거나 시간이 다 되면 다음 실행이 그 자리에서 이어서 함.
출력과 로그에는 건수와 문서 번호만. 계정 번호 · 이메일 · 사번은 없음.
"""
import logging
from argparse import ArgumentParser, ArgumentTypeError
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from uuid import UUID

from rag_pipeline.convert.errors import Limits
from rag_pipeline.jobs import JobConfigError, check_or_config_error, job_config, job_setting
from rag_pipeline.offboarding import accounts
from rag_pipeline.offboarding.account_values import Targets, Values, count_documents, read_values
from rag_pipeline.offboarding.accounts import Chosen, Leave, Rule, choose
from rag_pipeline.offboarding.embedding import Embedding
from rag_pipeline.offboarding.places import Places
from rag_pipeline.offboarding.values import Finder
from rag_pipeline.offboarding.walk import Run, Stop
from rag_pipeline.storage import build_archive_store, build_original_remover, build_original_store
from rag_shared.audit import last_account_events
from rag_shared.current_version import KST
from rag_shared.policy_settings.offboarding_purge import OffboardingPurge

log = logging.getLogger(__name__)

LONGEST_S = 6600.0
# 03:00 묶음(batch_dags/schedule.py)과 겹치지 않게 멈추는 때와, 그 뒤로 시작하지 않는 동안: 실패한 밤의 다시 하기가 묶음과 함께 돌지 않게
STOP_AT, START_AGAIN_AT = clock_time(2, 50), clock_time(3, 30)
NIGHTLY, BY_HAND = "offboarding", "offboarding: account picked by hand"  # 감사의 사유 글
READY_SQL = """
SELECT to_regclass('public.offboarding_purge') IS NOT NULL
   AND bool_and(has_column_privilege('public.user_account', name, 'SELECT')) FROM unnest(ARRAY['login_id', 'email', 'employee_no']) AS name
"""


def _day(text: str) -> datetime:
    try:
        return datetime.combine(date.fromisoformat(text), clock_time(), KST)
    except ValueError:
        raise ArgumentTypeError("YYYY-MM-DD 여야 합니다") from None


def _account(text: str) -> UUID:
    try:
        return UUID(text)
    except ValueError:  # 이메일을 적었을 수 있어 글을 되풀이하지 않음
        raise ArgumentTypeError("계정 번호(user_id)여야 합니다") from None


def arguments(parser: ArgumentParser) -> None:
    who = parser.add_mutually_exclusive_group()
    who.add_argument("--since", type=_day, metavar="<YYYY-MM-DD>",
                     help="이 날(한국 시간)부터 막힌 계정도 고름. 적지 않으면 설정이 켜진 뒤의 퇴사자만. 먼저 --dry-run 으로 볼 것")
    who.add_argument("--account", type=_account, action="append", metavar="<계정 번호>",
                     help="사람이 퇴사를 확인한 계정만 지움(여러 번 적을 수 있음). 막힌 계정이면 까닭 · 기다리는 날 · 문서 수를 보지 않음. 먼저 --dry-run 으로 볼 것")
    parser.add_argument("--dry-run", action="store_true", help="아무것도 바꾸지 않고 지울 문서의 번호와 수만 알림")


@dataclass(frozen=True)
class _Order:
    """이번 실행: 회사 설정과 명령이 받은 인자."""
    policy: OffboardingPurge
    now: datetime
    since: datetime | None
    picked: Collection[UUID]
    dry_run: bool

    def targets(self, leaves: Mapping[UUID, Leave]) -> Targets:
        return Targets(leaves, self.policy.reasons, self.policy.min_digits)


def time_left(now: datetime) -> float:
    """이번 실행이 쓸 수 있는 초."""
    local = now.astimezone(KST)
    stop, again = (datetime.combine(local, at, KST) for at in (STOP_AT, START_AGAIN_AT))
    if stop <= local < again:
        raise JobConfigError(f"{STOP_AT:%H:%M} ~ {START_AGAIN_AT:%H:%M} 에는 시작하지 않습니다(03:00 묶음과 겹침)")
    if local >= again:
        stop += timedelta(days=1)
    return min(LONGEST_S, (stop - local).total_seconds())


async def _enabled_since(conn, order: _Order) -> datetime:
    """설정이 켜진 것을 처음 본 때. 꺼져 있으면 비움."""
    started = await conn.fetchval(accounts.STARTED_SQL, accounts.CHECKPOINT)
    if not order.dry_run and order.policy.enabled != (started is not None):
        started = order.now if order.policy.enabled else None
        await conn.execute(accounts.START_SQL, accounts.CHECKPOINT, started)
    return started or order.now


async def _statuses(conn, users: Collection[UUID]) -> dict[UUID, str]:
    return {row["user_id"]: row["status"] for row in await conn.fetch(accounts.STATUS_SQL, list(users))}


async def _choose(conn, order: _Order, enabled_since: datetime) -> Chosen:
    if order.picked:
        statuses = await _statuses(conn, order.picked)
        if wrong := sum(statuses.get(user) != "inactive" for user in set(order.picked)):
            raise JobConfigError(f"--account 로 적은 계정 가운데 없거나 막히지 않은 것이 {wrong}개 있습니다")
        return Chosen(dict.fromkeys(order.picked, Leave(order.now, by_hand=True)))
    rule = Rule.of(order.policy, order.since or enabled_since, order.now)
    records = {row["user_id"]: row for row in await conn.fetch(accounts.RECORDS_SQL)}
    events = await last_account_events(conn, min([rule.since, *(row["deactivated_at"] for row in records.values())]))
    return choose(records, events, await _statuses(conn, {*records, *(event.user_id for event in events)}), rule)


def _notice(count: int, event: str, message: str) -> None:
    if count:
        log.warning(message, count, extra={"event": f"offboarding.{event}"})


async def _hold(conn, leaves: Mapping[UUID, Leave], state: str) -> None:
    await conn.executemany(accounts.HOLD_SQL, [(user, leave.at, leave.reason, leave.by_hand, state) for user, leave in leaves.items()])


async def _begin(conn, leaves: Mapping[UUID, Leave], values: Values) -> None:
    await conn.executemany(accounts.BEGIN_SQL, [
        (user, leave.at, leave.reason, leave.by_hand, sorted(values.by_user.get(user, {}))) for user, leave in leaves.items()])


async def _without_shared_mailboxes(conn, order: _Order, chosen: Chosen) -> Targets:
    """값이 든 문서가 `max_documents` 를 넘는 사람을 뺌: 공용 메일함이면 그 주소가 든 모든 문서의 원본이 사라짐. 사람이 짚은 계정은 세지 않음."""
    targets = order.targets(chosen.ready)
    counts = await count_documents(conn, await read_values(conn, targets), [user for user, leave in chosen.ready.items() if not leave.by_hand])
    over = {user: count for user, count in counts.items() if count > order.policy.max_documents}
    for count in over.values():
        log.warning("한 사람의 값이 든 문서가 %d건이라 지우지 않음. 공용 메일함이 아니면 --account 로 짚음(표 offboarding_purge 의 too_many)", count,
                    extra={"event": "offboarding.too_many"})
    if not order.dry_run:
        await _hold(conn, {user: chosen.ready[user] for user in over}, accounts.TOO_MANY)
    return order.targets({user: leave for user, leave in chosen.ready.items() if user not in over})


async def _open_places(conn, order: _Order, targets: Targets, values: Values) -> Places:
    formats, cfg = await job_setting(conn, "upload_formats"), job_config()
    limits = Limits(formats.max_pages, formats.timeout_seconds, memory_bytes=cfg.convert_memory_mb << 20)

    async def unchanged() -> None:
        if await read_values(conn, targets) != values:
            log.warning("대상 계정이나 그 값을 쓰는 사람이 바뀌어 멈춤", extra={"event": "offboarding.accounts_changed"})
            raise Stop

    return Places(conn, Finder(values.all), build_original_store(cfg), build_archive_store(cfg), build_original_remover(cfg), limits,
                  Embedding(conn, cfg), unchanged, BY_HAND if order.picked else NIGHTLY, order.dry_run)


async def purge_offboarded(conn, tally, since: datetime | None = None, account: Collection[UUID] | None = None, dry_run: bool = False) -> None:
    """`done` 은 값을 지운 판과 접수의 수(`--dry-run` 이면 지울 것의 수), `remaining` 은 시간이 다 되어 보지 못한 수."""
    if not await conn.fetchval(READY_SQL):
        raise JobConfigError("증분 20261229_01 과 user_account 의 칸 읽기 권한(rag-v2.4.26.prepare.sql)이 있어야 합니다")
    policy, now = await job_setting(conn, "offboarding_purge"), await conn.fetchval("SELECT now()")
    order = _Order(policy, now, since, account or (), dry_run)
    chosen = await _choose(conn, order, await _enabled_since(conn, order))
    if not dry_run:  # 꺼 둔 동안에도: 되살아난 것을 놓치면 감사가 떼어진 뒤에 다시 고르게 됨
        await conn.execute(accounts.STATE_SQL, chosen.back, accounts.REACTIVATED)
    if not policy.enabled and not dry_run:
        if order.picked:
            raise JobConfigError("퇴사자 폐기(offboarding_purge)가 꺼져 있습니다")
        log.info("퇴사자 폐기가 꺼져 있음", extra={"event": "offboarding.disabled"})
        return
    seconds = time_left(now)
    if not dry_run:
        await conn.execute(accounts.STATE_SQL, chosen.stopped, accounts.STOPPED)
        await _hold(conn, chosen.waiting, accounts.WAITING)
    _notice(chosen.unlisted, "unlisted", "까닭이 퇴사로 정한 값이 아니어서 지우지 않은 계정 %d명. 퇴사면 offboarding_purge 의 reasons 에 더하거나 --account 로 짚음")
    _notice(len(chosen.stopped), "stopped", "까닭이 이제 offboarding_purge 의 reasons 에 없어 멈춘 계정 %d명")
    await _purge(conn, tally, order, chosen, seconds)


async def _purge(conn, tally, order: _Order, chosen: Chosen, seconds: float) -> None:
    targets = await _without_shared_mailboxes(conn, order, chosen)
    values = await read_values(conn, targets)
    _notice(values.held, "held", "흔한 글과 겹치거나 다른 사람의 것일 수 있어 찾지 않은 값 %d개. 사람이 확인해야 함")
    if not order.dry_run:
        await _begin(conn, targets.leaves, values)
    log.info("폐기할 계정 %d명", len(values.users), extra={"event": "offboarding.accounts"})
    if not values.users:
        return
    places = await _open_places(conn, order, targets, values)
    if places.remover is None and not order.dry_run:
        log.warning("판 삭제 전용 열쇠가 없어 원본은 지우지 못함", extra={"event": "offboarding.no_purge_key"})
    try:
        for store in filter(None, (places.original, places.archive)):
            await check_or_config_error(store)
        await _walk(Run(conn, places, await _records(conn, values), values.users, tally, seconds), values)
    finally:
        places.close()


async def _records(conn, values: Values) -> list:
    """이어서 볼 사람의 줄. 찾을 값이 늘었으면 처음부터이므로 뺌(`--dry-run` 은 표를 고치지 않아 여기서 가림)."""
    rows = [row for row in await conn.fetch(accounts.RECORDS_SQL) if row["user_id"] in values.users]
    return [row for row in rows if set(row["searched"]) >= set(values.by_user[row["user_id"]])]


async def _walk(run: Run, values: Values) -> None:
    ended = await run.all()
    _notice(run.unread, "unread", "읽을 수 없어 값이 있는지 모르는 파일 %d개")
    _notice(run.places.partly_read, "partly_read", "메모 · 머리글처럼 글로 바꾸지 못한 부분이 있는 원본 %d개. 그 부분은 찾지 못함")
    _notice(run.places.unsure, "unsure_total", "줄이 나뉘어 남의 이메일일 수도 있어 지우지 않은 판과 접수 %d개. 사람이 확인해야 함")
    if run.places.dry_run:
        return
    whole = values.whole if ended and not run.left else ()
    done = [user for user in run.users if user in whole]
    await run.conn.execute(accounts.FINISH_SQL, done, accounts.DONE)
    await run.conn.execute(accounts.FINISH_SQL, [user for user in run.users if user not in done], accounts.OPEN)
