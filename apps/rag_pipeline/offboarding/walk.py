"""퇴사자 폐기의 훑기: 모든 판과 접수를 만든 차례로 한 바퀴. 한 밤에 못 끝내면 적어 둔 자리(시각과 번호)에서 그대로 이음.

한 바퀴를 끝낸 사람은 다음 밤에 그 바퀴를 시작한 때보다 하루 앞부터 봄. 새 사람은 돌던 바퀴가 끝난 뒤에 처음부터: 자리를 앞으로 되돌리면
날마다 퇴사자가 있는 회사는 끝까지 가지 못함. 찾는 값은 언제나 모든 사람의 것이고, 바퀴는 어디까지 봤는지를 적는 단위.
못 끝낸 것은 누구 때문인지와 함께 적음: 멈춘 사람 때문에 반쯤 지운 문서의 원본은 마지막 사본이라 다른 사람의 밤이 지우지 않음.
"""
import logging
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

import asyncpg

from rag_pipeline.jobs import Tally
from rag_pipeline.offboarding import accounts
from rag_pipeline.offboarding.items import BEFORE_ALL, LAP_FROM_SQL, OVERLAP, REMAINING_SQL, Item, Position, items_after, items_again
from rag_pipeline.offboarding.places import CannotPurge, Look, Places
from rag_pipeline.offboarding.redaction import VersionMoved
from rag_pipeline.reservation_locks import connection_lost
from rag_pipeline.storage import StorageError, StorageTransientError, storage_error_name
from rag_pipeline.storage.ports import StorageDamagedError
from rag_shared.current_version import KST

log = logging.getLogger(__name__)

MAX_SILENT = 5  # 저장소가 연달아 이만큼 답하지 않으면 그만둠
FROM_THE_START = (datetime(1970, 1, 1, tzinfo=KST), BEFORE_ALL)
HELD, TOO_MANY = "HELD:STOPPED_ACCOUNT", "HELD:TOO_MANY"
NOT_FAILED = ("DATA:", "HELD:")  # 읽을 수 없는 파일 · 사람이 정해야 하는 것. 다시 해도 같으므로 실패로 치지 않고 알림


class Stop(Exception):
    """더 가지 않고 여기까지 한 것을 적음. 시간이 다 된 것이 아니면 실패."""
    failed = True


class OutOfTime(Stop):
    failed = False


@dataclass
class Person:
    """대상 계정 하나의 `offboarding_purge` 줄 가운데 훑으며 바뀌는 것."""
    values: frozenset[str] = field(default=frozenset(), repr=False)  # 이 사람에게서 찾는 값
    left: set[UUID] = field(default_factory=set)  # 끝내지 못해 다음에 다시 볼 것
    checked: frozenset[UUID] = frozenset()  # 남의 이메일이라고 사람이 확인한 것
    docs: set[str] = field(default_factory=set)  # 이 사람 때문에 지운 문서
    removed: frozenset[UUID] = frozenset()  # 이 사람 때문에 원본을 지운(지우려고 표시한) 접수
    picked_at: datetime | None = None  # 사람이 짚은 때. 그 앞에 만든 것은 세지 않음

    def counts(self, created_at: datetime) -> bool:
        return self.picked_at is None or created_at > self.picked_at


@dataclass
class Lap:
    users: list[UUID]
    began: datetime  # 여기까지 만든 것은 이 바퀴가 모두 봄
    at: Position


@dataclass
class Run:
    """한 밤."""
    conn: object
    places: Places
    people: Mapping[UUID, Person]
    records: Sequence[Mapping]  # 이어서 볼 사람의 줄. 찾을 값이 늘어 처음부터 볼 사람은 없음
    held: Collection[UUID]  # 멈춘 사람이 끝내지 못하고 남긴 것
    max_documents: int
    tally: Tally
    deadline: float  # time.monotonic
    lap: Lap | None = None
    silent: int = 0  # 저장소가 연달아 답하지 않은 수
    unread: int = 0  # 읽을 수 없는 파일
    gone: int = 0  # 폐기가 지우지 않았는데 저장소에 없다고 적힌 원본
    unsure: int = 0  # 줄이 나뉘어 남의 이메일일 수도 있는 글이 있는 판 · 접수
    again: frozenset[UUID] = frozenset()  # 못 끝낸 것 가운데 이번에 이미 다시 본 것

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
        half, seen = (time.monotonic() + self.deadline) / 2, []
        for item in await items_again(self.conn, set().union(*(person.left for person in self.people.values()))):
            if time.monotonic() >= half:
                break
            await self._one(item)
            seen.append(item.item_id)
        await self._save_people()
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
        if sum(map(len, running.values())) < len(self.people):
            points = [seen.get(user) for user in self.people]
            start = FROM_THE_START if None in points else (min(points) - OVERLAP, BEFORE_ALL)
            await self._go_round(Lap(list(self.people), await self.conn.fetchval(LAP_FROM_SQL), start))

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
                await self._save_people()
                await self._save_lap()

    async def _save_people(self) -> None:
        """자리보다 먼저 적음: 그 사이에 끊겨도 못 끝낸 것을 잊지 않음."""
        if not self.places.dry_run:
            await self.conn.executemany(accounts.PERSON_SQL, [(user, sorted(person.left), sorted(person.docs)) for user, person in self.people.items()])

    async def _save_lap(self) -> None:
        if not self.places.dry_run:
            await self.conn.execute(accounts.LAP_SQL, self.lap.users, self.lap.began, *self.lap.at)

    async def _one(self, item: Item) -> None:
        if item.item_id in self.again:
            return
        if time.monotonic() >= self.deadline:
            log.info("시간이 다 되어 다음 실행이 이어서 함", extra={"event": "job.partial"})
            raise OutOfTime
        begun = [user for user, person in self.people.items() if item.intake_id in person.removed]
        try:
            look = await self.places.look(item, bool(begun))
        except (CannotPurge, StorageError, ValueError, OSError, asyncpg.PostgresError) as e:
            return self._failed(item, e, self.people)  # 누구의 값이 있는지 모름
        users = list(dict.fromkeys([*(begun if look.unfinished else ()), *self._with(look.values)]))
        try:
            await self._purge(item, look, users)
        except (CannotPurge, VersionMoved, StorageError, ValueError, OSError, asyncpg.PostgresError) as e:
            self._failed(item, e, users or self.people)

    def _waiting_for(self, item: Item) -> list[UUID]:
        return [user for user, person in self.people.items() if item.item_id in person.left]

    def _with(self, values: Collection[str]) -> list[UUID]:
        return [user for user, person in self.people.items() if not person.values.isdisjoint(values)]

    async def _purge(self, item: Item, look: Look, users: list[UUID]) -> None:
        if not users:
            self.places.must_have_original(item, look)
        elif not self.places.dry_run:
            self._allowed(item, users)
            await self.places.before_writing()
            self.places.on_written = self._begin
            await self.places.purge(item, look, users)
        if not look.original and item.intake_id not in self.places.removed:
            self.gone += 1
        self.silent, waited = 0, bool(self._waiting_for(item))
        for person in self.people.values():
            person.left.discard(item.item_id)
        await self._doubt(item, look, purged=bool(users) and not self.places.dry_run)
        if waited and not users:
            await self._end_cut_short(item)
        if users:
            self.tally.done += 1
            event = "found" if self.places.dry_run else "purged"
            log.info("문서 %s: %s", item.doc_id, "지울 것이 있음" if event == "found" else "퇴사자의 값을 지움", extra={
                "event": f"offboarding.{event}", "raw_id": str(item.item_id)})

    async def _end_cut_short(self, item: Item) -> None:
        """원본을 지운 바로 뒤에 끊겨 이력에 남지 않은 것."""
        cut_short = item.intake_id in self.places.removed and not self._waiting_for(item)
        if cut_short and not self.places.dry_run:
            await self.places.record(item)

    def _allowed(self, item: Item, users: list[UUID]) -> None:
        if item.item_id in self.held:
            raise CannotPurge(HELD)
        for person in map(self.people.get, users):
            if person.counts(item.created_at) and len(person.docs | {item.doc_id}) > self.max_documents:
                raise CannotPurge(TOO_MANY)

    async def _begin(self, item: Item, users: list[UUID]) -> None:
        """지우기 앞에 누구 때문인지부터 적음: 반쯤 지우고 끊긴 뒤 그 사람이 되살아나도 남은 원본을 알아봄."""
        for person in map(self.people.get, users):
            person.left.add(item.item_id)
            if person.counts(item.created_at):
                person.docs.add(item.doc_id)
        await self._save_people()

    async def _doubt(self, item: Item, look: Look, *, purged: bool) -> None:
        """모르는 이메일이 남았으면 사람이 확인할 때까지 그 사람을 끝난 것으로 적지 않음."""
        values = await self.places.doubts(item, look, purged=purged)
        users = [user for user in self._with(values) if item.item_id not in self.people[user].checked]
        for user in users:
            self.people[user].left.add(item.item_id)
        if users:
            self.unsure += 1
            log.warning("문서 %s 에 줄이 나뉘어 남의 이메일일 수도 있는 글이 있음", item.doc_id, extra={"event": "offboarding.unsure", "raw_id": str(item.item_id)})

    def _failed(self, item: Item, error: Exception, users: Collection[UUID]) -> None:
        if connection_lost(self.conn):
            raise error
        for user in users:
            self.people[user].left.add(item.item_id)
        code = _why(error)
        self.unread += code.startswith("DATA:")  # 값이 있는지 모름
        self.tally.failed += not code.startswith(NOT_FAILED)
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
