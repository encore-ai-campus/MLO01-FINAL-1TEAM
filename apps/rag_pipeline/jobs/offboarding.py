"""퇴사자 폐기 `purge_offboarded`(경계 계약 5.5, 계정 `rag_pipeline`): 퇴사한 사람의 이메일 · 사번을 DB 의 글 · 옛 조각 JSON · 원본에서 지움.

되돌릴 수 없으므로 확실하지 않으면 지우지 않고 건수로 알림. 처음 고른 계정은 모든 판과 접수를, 그다음 밤부터는 새로 생긴 것과 못 끝낸 것만 봄.
어디까지 봤는지는 `offboarding_purge` 에 적고, 끊기거나 시간이 다 되면 다음 실행이 그 자리에서 이어서 함.
출력과 로그에는 건수와 문서 번호만. 계정 번호 · 이메일 · 사번은 없음.
"""
import asyncio
import logging
import time
from argparse import ArgumentParser, ArgumentTypeError
from collections.abc import Collection, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import time as clock_time
from itertools import batched
from uuid import UUID

import asyncpg

from rag_pipeline.config import Config
from rag_pipeline.convert.errors import Limits
from rag_pipeline.embedding_slots import embedding_slot, load_embedder
from rag_pipeline.jobs import JobConfigError, Tally, check_or_config_error, job_config, job_setting
from rag_pipeline.offboarding import accounts
from rag_pipeline.offboarding.accounts import Chosen, Rule, Values, choose, read_values
from rag_pipeline.offboarding.items import BEFORE_ALL, LIMIT_SQL, OVERLAP, Item, items_after, items_again
from rag_pipeline.offboarding.places import CannotPurge, Places
from rag_pipeline.offboarding.redaction import VersionMoved
from rag_pipeline.offboarding.values import Finder
from rag_pipeline.reservation_locks import connection_lost
from rag_pipeline.storage import StorageError, build_archive_store, build_original_remover, build_original_store, storage_error_name
from rag_shared.audit import last_account_events
from rag_shared.current_version import KST
from rag_shared.embed_check import EmbeddingModelMismatch
from rag_shared.policy_settings.offboarding_purge import OffboardingPurge

log = logging.getLogger(__name__)

BUDGET_S = 6600.0  # 01:00 에 시작해 03:00 묶음 앞에 멈춤. 다음 실행이 이어서 함
MAX_SILENT = 5  # 저장소가 연달아 이만큼 실패하면 그만둠
FROM_THE_START = datetime(1970, 1, 1, tzinfo=KST)
READY_SQL = """
SELECT to_regclass('public.offboarding_purge') IS NOT NULL
   AND bool_and(has_column_privilege('public.user_account', name, 'SELECT')) FROM unnest(ARRAY['login_id', 'email', 'employee_no']) AS name
"""


def _day(text: str) -> datetime:
    try:
        return datetime.combine(date.fromisoformat(text), clock_time(), KST)
    except ValueError:
        raise ArgumentTypeError("YYYY-MM-DD 여야 합니다") from None


def arguments(parser: ArgumentParser) -> None:
    parser.add_argument("--since", type=_day, metavar="<YYYY-MM-DD>",
                        help="이 날(한국 시간)부터 막힌 계정도 고름. 적지 않으면 설정이 켜진 뒤의 퇴사자만. 먼저 --dry-run 으로 볼 것")
    parser.add_argument("--dry-run", action="store_true", help="아무것도 바꾸지 않고 지울 문서의 번호와 수만 알림")


class _Stop(Exception):
    """더 가지 않고 여기까지 한 것을 적음. 시간이 다 된 것이 아니면 실패."""
    failed = True


class _OutOfTime(_Stop):
    failed = False


class _Embedding:
    """처음 필요할 때 연결함: 원본에서만 찾은 문서는 임베딩이 필요 없음. 한 번 실패하면 이번 실행에서는 더 부르지 않음."""

    def __init__(self, conn, cfg: Config) -> None:
        self.conn, self.cfg, self.client, self.down = conn, cfg, None, False

    async def __call__(self, texts: Collection[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for part in batched(texts, self.cfg.embed_batch_size):
            vectors += await self._embed(list(part))
        return vectors

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        if self.down:
            raise CannotPurge("TEMP:EMBED")
        if self.client is None:
            try:
                _, self.client = await asyncio.to_thread(load_embedder, self.cfg)
            except (ValueError, OSError) as e:  # 다른 모델, 토크나이저 파일이 없거나 다름
                raise JobConfigError(f"임베딩을 쓸 수 없습니다({type(e).__name__})") from None
        try:
            async with embedding_slot(self.conn, self.cfg.embed_slots):
                return await asyncio.to_thread(self.client.embed_passages, texts)
        except EmbeddingModelMismatch as e:
            raise JobConfigError(f"임베딩을 쓸 수 없습니다({type(e).__name__})") from None
        except asyncpg.PostgresError:
            raise
        except Exception as e:  # noqa: BLE001  서버가 답하지 않음 · 답의 모양이 틀림
            self.down = True
            log.warning("임베딩 서버가 답하지 않아 DB 의 글을 가리지 못함", extra={"event": "offboarding.embed_down", "code": type(e).__name__})
            raise CannotPurge("TEMP:EMBED") from None


@dataclass
class _Run:
    """훑기 하나. `left` 는 끝내지 못해 다음에 다시 볼 것."""
    conn: object
    places: Places
    users: list[UUID]
    tally: Tally
    until: datetime  # 여기까지만 "훑음"으로 적음
    left: set[UUID]
    deadline: float = field(default_factory=lambda: time.monotonic() + BUDGET_S)
    silent: int = 0  # 저장소가 연달아 실패한 수
    unread: int = 0  # 읽을 수 없는 파일

    async def all(self, since: datetime) -> bool:
        """끝까지 봤으면 True."""
        try:
            again = await items_again(self.conn, self.left)
            for item in again:
                await self._one(item)
            await self._save(None)
            await self._pages(since, {item.item_id for item in again})
        except _Stop as e:
            self.tally.failed += e.failed
            return False
        return True

    async def _pages(self, at: datetime, skip: Collection[UUID]) -> None:
        """`skip` 은 이번 실행이 이미 본 것."""
        item_id = BEFORE_ALL
        while page := await items_after(self.conn, at, item_id):
            at, item_id = await self._page(page, skip)

    async def _page(self, page: list[Item], skip: Collection[UUID]) -> tuple[datetime, UUID]:
        seen = None
        try:
            for item in page:
                if item.item_id not in skip:
                    await self._one(item)
                seen = item
        finally:
            if seen is not None and not connection_lost(self.conn):
                await self._save(min(seen.created_at, self.until))
        return seen.created_at, seen.item_id

    async def _save(self, through: datetime | None) -> None:
        if not self.places.dry_run:
            await self.conn.execute(accounts.SAVE_SQL, self.users, through, sorted(self.left))

    async def _one(self, item: Item) -> None:
        if time.monotonic() >= self.deadline:
            log.info("시간이 다 되어 다음 실행이 이어서 함", extra={"event": "job.partial"})
            raise _OutOfTime
        with self._counted(item):
            result = await self.places.purge(item)
            self.left.discard(item.item_id)
            self.silent = 0
            if result != "clean":
                self.tally.done += 1
                log.info("문서 %s: %s", item.doc_id, "지울 것이 있음" if result == "found" else "퇴사자의 값을 지움", extra={
                    "event": f"offboarding.{result}", "raw_id": str(item.item_id)})

    @contextmanager
    def _counted(self, item: Item):
        try:
            yield
        except (JobConfigError, _Stop):
            raise
        except (CannotPurge, VersionMoved, StorageError, ValueError, OSError, asyncpg.PostgresError) as e:
            if connection_lost(self.conn):
                raise
            self._failed(item, e)

    def _failed(self, item: Item, error: Exception) -> None:
        self.left.add(item.item_id)
        code = getattr(error, "code", None) or getattr(error, "sqlstate", None) or storage_error_name(error)
        if code.startswith("DATA:"):  # 파일을 읽을 수 없음: 값이 있는지 모름
            self.unread += 1
        else:
            self.tally.failed += 1
        log.warning("문서 %s 을 끝내지 못함. 다음 실행이 다시 봄", item.doc_id, extra={
            "event": "offboarding.left", "code": code, "raw_id": str(item.item_id)})
        self.silent = self.silent + 1 if isinstance(error, (StorageError, TimeoutError)) else 0
        if self.silent == MAX_SILENT:
            log.error("저장소가 연달아 %d번 실패해 그만둠", MAX_SILENT, extra={"event": "offboarding.store_down", "code": code})
            raise _Stop from None


async def _enabled_since(conn, policy: OffboardingPurge, now: datetime, *, write: bool) -> datetime:
    """설정이 켜진 것을 처음 본 때. 꺼져 있으면 비움."""
    started = await conn.fetchval(accounts.STARTED_SQL, accounts.CHECKPOINT)
    if write and policy.enabled != (started is not None):
        started = now if policy.enabled else None
        await conn.execute(accounts.START_SQL, accounts.CHECKPOINT, started)
    return started or now


async def _choose(conn, rule: Rule) -> Chosen:
    records = {row["user_id"]: row for row in await conn.fetch(accounts.RECORDS_SQL)}
    events = await last_account_events(conn, min([rule.since, *(row["deactivated_at"] for row in records.values())]))
    users = [*records, *(event.user_id for event in events)]
    statuses = {row["user_id"]: row["status"] for row in await conn.fetch(accounts.STATUS_SQL, users)}
    return choose(records, events, statuses, rule)


def _notice(count: int, event: str, message: str) -> None:
    if count:
        log.warning(message, count, extra={"event": f"offboarding.{event}"})


def _open_places(conn, values: Values, limits: Limits, cfg: Config) -> Places:
    async def unchanged() -> None:
        if await read_values(conn, values.by_user) != values:
            log.warning("대상 계정이나 그 값을 쓰는 사람이 바뀌어 멈춤", extra={"event": "offboarding.accounts_changed"})
            raise _Stop

    return Places(conn, Finder(values.all), build_original_store(cfg), build_archive_store(cfg), build_original_remover(cfg), limits,
                  _Embedding(conn, cfg), unchanged)


async def _begin(conn, chosen: Chosen, values: Values) -> None:
    async with conn.transaction():
        await conn.execute(accounts.STOP_SQL, chosen.stopped)
        await conn.executemany(accounts.BEGIN_SQL, [(user, at, sorted(values.by_user.get(user, {}))) for user, at in chosen.ready.items()])


def _starting_point(records: Iterable, users: Collection[UUID], values: Values) -> datetime:
    """가장 덜 본 사람의 자리. 처음이거나 찾을 값이 늘었으면 처음부터."""
    points = {row["user_id"]: row["scanned_through"] for row in records if set(row["searched"]) >= set(values.by_user.get(row["user_id"], ()))}
    found = [points.get(user) for user in users]
    return FROM_THE_START if None in found else min(found) - OVERLAP


async def _walk(run: _Run, since: datetime, values: Values) -> None:
    ended = await run.all(since)
    _notice(run.unread, "unread", "읽을 수 없어 값이 있는지 모르는 파일 %d개")
    _notice(run.places.partly_read, "partly_read", "메모 · 머리글처럼 글로 바꾸지 못한 부분이 있는 원본 %d개. 그 부분은 찾지 못함")
    if run.places.dry_run:
        return
    if ended:
        await run.conn.execute(accounts.SAVE_SQL, run.users, run.until, sorted(run.left))
    done = [user for user in run.users if ended and not run.left and user in values.whole]
    await run.conn.execute(accounts.FINISH_SQL, done, accounts.DONE)
    await run.conn.execute(accounts.FINISH_SQL, [user for user in run.users if user not in done], accounts.OPEN)


async def purge_offboarded(conn, tally, since: datetime | None = None, dry_run: bool = False) -> None:
    """`done` 은 값을 지운 판과 접수의 수(`--dry-run` 이면 지울 것의 수)."""
    if not await conn.fetchval(READY_SQL):
        raise JobConfigError("증분 20261229_01 과 user_account 의 칸 읽기 권한(rag-v2.4.26.prepare.sql)이 있어야 합니다")
    policy, now = await job_setting(conn, "offboarding_purge"), await conn.fetchval("SELECT now()")
    enabled_since = await _enabled_since(conn, policy, now, write=not dry_run)
    if not policy.enabled and not dry_run:
        log.info("퇴사자 폐기가 꺼져 있음", extra={"event": "offboarding.disabled"})
        return
    chosen = await _choose(conn, Rule.of(policy, since or enabled_since, now))
    values = await read_values(conn, chosen.ready)
    _notice(chosen.unlisted, "unlisted", "까닭이 퇴사로 정한 값이 아니어서 지우지 않은 계정 %d명. 퇴사면 offboarding_purge 의 reasons 에 더함")
    _notice(values.held, "held", "흔한 글과 겹치거나 다른 사람이 쓰고 있어 찾지 않은 값 %d개. 사람이 확인해야 함")
    if not dry_run:
        await _begin(conn, chosen, values)
    users = [user for user in chosen.ready if values.by_user.get(user)]
    log.info("폐기할 계정 %d명", len(users), extra={"event": "offboarding.accounts"})
    if users:
        await _purge(conn, tally, users, values, dry_run)


async def _purge(conn, tally, users: list[UUID], values: Values, dry_run: bool) -> None:
    formats = await job_setting(conn, "upload_formats")
    cfg = job_config()
    limits = Limits(formats.max_pages, formats.timeout_seconds, memory_bytes=cfg.convert_memory_mb << 20)
    records = [row for row in await conn.fetch(accounts.RECORDS_SQL) if row["user_id"] in users]
    until = await conn.fetchval(LIMIT_SQL)
    places = _open_places(conn, values, limits, cfg)
    places.dry_run = dry_run
    if places.remover is None and not dry_run:
        log.warning("판 삭제 전용 열쇠가 없어 원본은 지우지 못함", extra={"event": "offboarding.no_purge_key"})
    try:
        for store in filter(None, (places.original, places.archive)):
            await check_or_config_error(store)
        run = _Run(conn, places, users, tally, until, {item for row in records for item in row["left_ids"]})
        await _walk(run, _starting_point(records, users, values), values)
    finally:
        for store in (places.original, places.archive, places.remover):
            if store is not None:
                store.close()
