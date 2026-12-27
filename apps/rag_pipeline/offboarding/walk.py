"""퇴사자 폐기의 훑기: 모든 판과 접수를 만든 차례로 한 바퀴. 한 밤에 못 끝내면 적어 둔 자리(시각과 번호)에서 그대로 이음.

한 바퀴를 끝낸 사람은 다음 밤에 그 바퀴를 시작한 때보다 하루 앞부터 봄. 새 사람은 돌던 바퀴가 끝난 뒤에 처음부터: 자리를 앞으로 되돌리면
날마다 퇴사자가 있는 회사는 끝까지 가지 못함. 찾는 값은 언제나 모든 사람의 것이고, 바퀴는 어디까지 봤는지를 적는 단위.
"""
import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

import asyncpg

from rag_pipeline.jobs import JobConfigError, Tally
from rag_pipeline.offboarding import accounts
from rag_pipeline.offboarding.items import BEFORE_ALL, LAP_FROM_SQL, OVERLAP, REMAINING_SQL, Item, Position, items_after, items_again
from rag_pipeline.offboarding.places import CannotPurge, Places
from rag_pipeline.offboarding.redaction import VersionMoved
from rag_pipeline.reservation_locks import connection_lost
from rag_pipeline.storage import StorageError, StorageTransientError, storage_error_name
from rag_pipeline.storage.ports import StorageDamagedError
from rag_shared.current_version import KST

log = logging.getLogger(__name__)

MAX_SILENT = 5  # 저장소가 연달아 이만큼 답하지 않으면 그만둠
FROM_THE_START = (datetime(1970, 1, 1, tzinfo=KST), BEFORE_ALL)


class Stop(Exception):
    """더 가지 않고 여기까지 한 것을 적음. 시간이 다 된 것이 아니면 실패."""
    failed = True


class OutOfTime(Stop):
    failed = False


@dataclass
class Lap:
    users: list[UUID]
    began: datetime  # 여기까지 만든 것은 이 바퀴가 모두 봄
    at: Position


@dataclass
class Run:
    """한 밤. `left` 는 끝내지 못해 다음에 다시 볼 것."""
    conn: object
    places: Places
    records: Sequence[dict]  # 대상 계정의 `offboarding_purge` 줄. 찾을 값이 늘어 처음부터 볼 사람은 없음
    users: list[UUID]
    tally: Tally
    seconds: float
    left: set[UUID] = field(default_factory=set)
    lap: Lap | None = None
    silent: int = 0  # 저장소가 연달아 답하지 않은 수
    unread: int = 0  # 읽을 수 없는 파일
    again: frozenset[UUID] = frozenset()  # 못 끝낸 것 가운데 이번에 이미 다시 본 것

    def __post_init__(self) -> None:
        self.deadline = time.monotonic() + self.seconds
        self.left |= {item for row in self.records for item in row["left_ids"]}

    async def all(self) -> bool:
        """모든 사람이 한 바퀴를 끝냈으면 True."""
        try:
            await self._again()
            await self._laps()
        except Stop as e:
            self.tally.failed += e.failed
            if self.lap:
                self.tally.remaining = await self.conn.fetchval(REMAINING_SQL, *self.lap.at)
            return False
        return True

    async def _again(self) -> None:
        """못 끝낸 것부터. 시간의 절반까지만: 읽는 데 오래 걸리는 파일이 많아도 바퀴는 앞으로 감."""
        half, seen = time.monotonic() + self.seconds / 2, []
        for item in await items_again(self.conn, self.left):
            if time.monotonic() >= half:
                break
            await self._one(item)
            seen.append(item.item_id)
        await self._save_left()
        self.again = frozenset(seen)

    async def _laps(self) -> None:
        seen, running = {}, defaultdict(list)
        for row in self.records:
            if row["lap_from"] is None:
                seen[row["user_id"]] = row["seen_until"]
            else:
                running[row["lap_at"], row["lap_id"], row["lap_from"]].append(row["user_id"])
        # 많이 간 바퀴부터 따로: 사람이 짚은 실행이 앞쪽에서 끊겨도 다른 사람들의 자리를 되돌리지 않음
        for (at, item_id, began), users in sorted(running.items(), reverse=True):
            await self._go_round(Lap(users, began, (at, item_id)))
            seen |= dict.fromkeys(users, began)
        if sum(map(len, running.values())) < len(self.users):
            points = [seen.get(user) for user in self.users]
            start = FROM_THE_START if None in points else (min(points) - OVERLAP, BEFORE_ALL)
            await self._go_round(Lap(self.users, await self.conn.fetchval(LAP_FROM_SQL), start))

    async def _go_round(self, lap: Lap) -> None:
        self.lap = lap
        while page := await items_after(self.conn, lap.at):
            await self._page(page)
        self.lap = None
        if not self.places.dry_run:
            await self.conn.execute(accounts.LAP_END_SQL, lap.users, lap.began)

    async def _page(self, page: list[Item]) -> None:
        try:
            for item in page:
                await self._one(item)
                self.lap.at = item.position
        finally:
            if not connection_lost(self.conn):
                await self._save_left()
                await self._save_lap()

    async def _save_left(self) -> None:
        """자리보다 먼저 적음: 그 사이에 끊겨도 못 끝낸 것을 잊지 않음."""
        if not self.places.dry_run:
            await self.conn.execute(accounts.LEFT_SQL, self.users, sorted(self.left))

    async def _save_lap(self) -> None:
        if not self.places.dry_run:
            await self.conn.execute(accounts.LAP_SQL, self.lap.users, self.lap.began, *self.lap.at)

    async def _one(self, item: Item) -> None:
        if item.item_id in self.again:
            return
        if time.monotonic() >= self.deadline:
            log.info("시간이 다 되어 다음 실행이 이어서 함", extra={"event": "job.partial"})
            raise OutOfTime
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
        except (JobConfigError, Stop):
            raise
        except (CannotPurge, VersionMoved, StorageError, ValueError, OSError, asyncpg.PostgresError) as e:
            if connection_lost(self.conn):
                raise
            self._failed(item, e)

    def _failed(self, item: Item, error: Exception) -> None:
        self.left.add(item.item_id)
        code = _why(error)
        if code.startswith("DATA:"):  # 파일을 읽을 수 없음: 값이 있는지 모름
            self.unread += 1
        else:
            self.tally.failed += 1
        log.warning("문서 %s 을 끝내지 못함. 다음 실행이 다시 봄", item.doc_id, extra={
            "event": "offboarding.left", "code": code, "raw_id": str(item.item_id)})
        self.silent = self.silent + 1 if _no_answer(error) else 0
        if self.silent == MAX_SILENT:
            log.error("저장소가 연달아 %d번 답하지 않아 그만둠", MAX_SILENT, extra={"event": "offboarding.store_down", "code": code})
            raise Stop from None


def _no_answer(error: Exception) -> bool:
    """권한 거절 · 없음 · 어긋난 내용은 저장소가 답한 것이라, 그 문서만 남기고 계속 감."""
    return isinstance(error, (StorageTransientError, TimeoutError)) and not isinstance(error, StorageDamagedError)


def _why(error: Exception) -> str:
    """까닭의 이름. 예외의 글은 남기지 않음(DB 의 값이 들 수 있음)."""
    if isinstance(error, CannotPurge):
        return error.code
    return getattr(error, "sqlstate", None) or storage_error_name(error)
