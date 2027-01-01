"""퇴사자 폐기: 판(또는 판이 되지 않은 접수) 하나의 세 곳 — DB 의 글, 옛 조각 JSON, 원본 — 을 따로 보고, 한 곳에라도 값이 있으면 셋을 모두 처리.

올릴 때 이미 가리거나 뺀 글이 있어 DB 에는 없고 원본에만 있는 것이 흔함. 차례는 DB → JSON → 원본이고, 끊기면 다음 실행이 남은 것을 다시 읽고
이어서 지움. 원본은 지우기 앞에 `document_intake.original_gone_at` 을 찍고, 그렇게 표시한 것은 읽지 않고 지움: 지운 뒤에 찍다 끊기면 그 문서의 다음 업로드가 건너뛰어짐.
"""
import asyncio
import json
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from uuid import UUID

from rag_pipeline.convert.errors import ConvertError, Limits
from rag_pipeline.convert.process import Reading, convert
from rag_pipeline.convert_step import CONVERT_KEY, CONVERT_LOCK
from rag_pipeline.offboarding.items import Item
from rag_pipeline.offboarding.redaction import Embed, Redactor, VersionText, redact_in_database
from rag_pipeline.offboarding.values import Finder
from rag_pipeline.original import unpack
from rag_pipeline.reservation_locks import advisory_lock
from rag_pipeline.storage import ArchiveStore, OriginalStore, Storage, StorageContentError
from rag_shared.account_state import lock_accounts, lock_offboarding_users, run_to_finish
from rag_shared.text_reading import ReadFailed
from rag_shared.upload_formats import MARKDOWN

# 바꾸며 글을 읽지 못했거나 틀리게 읽었을 수 있는 것(변환 경고). 여기 든 값은 찾지 못하므로 건수로 알림. 그림은 뺌(경계 계약 5.5: 그림 안의 이름은 찾지 못함)
UNREAD = frozenset(f"WARN:CONVERT_{name}" for name in (
    "COMMENT", "EMBEDDED", "FILLED_FIELD", "HEADER_FOOTER", "HIDDEN", "MARGIN_LINE", "OCR_LAYER", "PLACEHOLDER", "ROTATED", "SCANNED_PAGE", "UNREADABLE", "UNREAD_PAGE", "UNUSED_NOTE"))
MARK_SQL = "UPDATE document_intake SET original_gone_at = coalesce(original_gone_at, now()) WHERE intake_id = $1"
UNMARK_SQL = """
UPDATE document_intake SET original_gone_at = NULL
WHERE intake_id = $1 AND NOT EXISTS (SELECT FROM offboarding_purge WHERE $1 = ANY(removed_originals))
"""
# 같은 표시를 사람도 찍으므로(잃은 원본, store_move gone) 폐기가 지운 것은 따로 적음
REMOVED_SQL = """
UPDATE offboarding_purge SET removed_originals = array_append(removed_originals, $2::uuid) WHERE user_id = ANY($1::uuid[]) AND $2 <> ALL(removed_originals)
"""
UNREMOVE_SQL = "UPDATE offboarding_purge SET removed_originals = array_remove(removed_originals, $2::uuid) WHERE user_id = ANY($1::uuid[])"
DONE_SQL = """
INSERT INTO doc_lineage_event (doc_lineage_key, doc_id, version_id, intake_id, stage, outcome, metrics_json)
SELECT $1::varchar, (SELECT doc_id FROM document WHERE doc_id = $2::varchar), $3, $4, 'redacted', 'ok', $5::jsonb
"""


class CannotPurge(Exception):
    """이번에는 이것을 끝내지 못함. `code` 는 까닭의 이름이고 글이나 값은 들지 않음."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Look:
    """지우기 앞에 본 것."""
    kept: list[bytes]  # 보관본
    original: bool  # 원본이 있음
    texts: list[str | None] = field(repr=False)
    values: frozenset[str] = field(repr=False)  # 세 곳에 있는 값
    unfinished: bool = False  # 지우려고 표시한 원본이 남음


@dataclass
class Places:
    conn: object
    finder: Finder = field(repr=False)
    original: OriginalStore
    archive: ArchiveStore | None
    remover: Storage | None  # 판 삭제 전용 열쇠로 연 원본 저장소(16차 171줄). 없으면 원본은 지우지 않음
    limits: Limits
    reading: Reading | None  # 스캔본을 읽는 법
    embed: Embed
    before_writing: Callable[[], Awaitable[None]]  # 대상 계정이 그대로인지 되돌릴 수 없는 일 앞에서 다시 봄
    reason: str  # 감사의 사유 글: 밤 작업인지 사람이 짚은 것인지
    dry_run: bool = False
    removed: set[UUID] = field(default_factory=set)  # 폐기가 원본을 지운 접수
    partly_read: int = 0  # 읽지 못했거나 틀리게 읽었을 수 있는 글이 있는 원본의 수
    on_written: Callable[[Item, Collection[UUID]], Awaitable[None]] | None = None

    async def look(self, item: Item, begun: bool) -> Look:
        """`begun` 은 대상 계정 때문에 원본을 지우려고 이미 표시한 것(`removed_originals`). 그 원본만 읽지 않아도 지울 것이고,
        나머지는 읽어서 지금 대상인 사람의 값이 있을 때만: 다시 볼 것(`left_ids`)에는 못 읽은 것과 모르는 이메일도 있음."""
        kept = await self._archived(item)
        original = await self._has_original(item)
        texts = [*await self._database_texts(item), *_archived_texts(kept)]
        if begun and original:
            return Look(kept, original, texts, frozenset(self.finder.values(*texts)), unfinished=True)
        if original:
            texts.append(await self._readable(item, here=self.finder.found(*texts)))
        return Look(kept, original, texts, frozenset(self.finder.values(*texts)))

    async def _readable(self, item: Item, *, here: bool) -> str | None:
        """원본의 글. 읽을 수 없어도 DB 의 글에 값이 있으면(`here`) 지울 것이라 넘어감."""
        try:
            return await self._original_text(item)
        except (CannotPurge, StorageContentError):
            if here:
                return None
            raise

    async def _check_under_lock(self) -> None:
        async with self.conn.transaction():
            await lock_accounts(self.conn)
            await self.before_writing()

    async def purge(self, item: Item, look: Look, users: Collection[UUID]) -> None:
        wrote = False
        if await self._must_redact(item):
            await redact_in_database(self.conn, item, Redactor(self.finder, self.embed, self.reason, self.before_writing))
            wrote = True
            if self.on_written is not None:
                await self.on_written(item, users)
        if look.kept:
            async with lock_offboarding_users(self.conn, users):
                await self._check_under_lock()
                await run_to_finish(self.archive.remove, item.version_id)
        if look.original:
            await self._remove_original(item, users, mark_written=not wrote)
        else:
            self.must_have_original(item, look)
        await self._confirm(item)
        await self.record(item)

    async def doubts(self, item: Item, look: Look, *, purged: bool) -> set[str]:
        """남은 글에 있는, 남의 이메일일 수도 있는 값."""
        return self.finder.unsure(*(await self._database_texts(item) if purged else look.texts))

    @staticmethod
    def must_have_original(item: Item, look: Look) -> None:
        """없다고 적지 않았는데 저장소에 없음: 다른 저장소에 남았을 수 있어 끝난 것으로 보지 않음."""
        if not look.original and not item.marked:
            raise CannotPurge("OPS:ORIGINAL_MISSING")

    async def _must_redact(self, item: Item) -> bool:
        """DB 에 값이 없어도 한 번은 부름: 폐기한 판이라는 표시(`pii_purged_at`)와 감사를 남김."""
        if item.version_id is None:
            return False
        return not item.redacted or await self._in_database(item)

    async def _database_texts(self, item: Item) -> list[str | None]:
        return [] if item.version_id is None else (await VersionText.read(self.conn, item.version_id)).texts()

    async def _in_database(self, item: Item) -> bool:
        return self.finder.found(*await self._database_texts(item))

    async def _archived(self, item: Item) -> list[bytes]:
        """DB 의 고정이 아니라 이름으로 찾음: 고정하기 앞에 끊긴 것과 고정을 비운 뒤에 끊긴 것도 있음."""
        if item.version_id is None:
            return []
        if self.archive is None:
            if await self.conn.fetchval("SELECT chunk_archive_uri IS NOT NULL FROM document_version WHERE version_id = $1", item.version_id):
                raise CannotPurge("OPS:ARCHIVE_UNCONFIGURED")
            return []
        return await asyncio.to_thread(self.archive.read_all, item.version_id)

    async def _has_original(self, item: Item) -> bool:
        if not item.object_version_id:  # 어느 것인지 모르지만 있음: DB 의 글까지는 가리고, 읽거나 지울 때 알림
            return True
        return await asyncio.to_thread(self.original.has_version, item.lineage, item.object_version_id)

    async def _original_text(self, item: Item) -> str:
        self._pinned(item)
        data = await asyncio.to_thread(self.original.read, item.lineage, item.object_version_id, item.file_hash)
        try:
            original = unpack(data)
        except ValueError:
            raise CannotPurge("DATA:INVALID_VALUE:file") from None
        if original.source_format == MARKDOWN:
            return original.text
        try:
            async with advisory_lock(self.conn, CONVERT_LOCK, CONVERT_KEY, wait=True):  # 바꾸기는 서버에서 한 번에 하나(convert_step)
                done = await convert(original.file, original.source_format, self.limits, self.reading)
        except ConvertError as e:
            raise CannotPurge(e.code) from None
        except ReadFailed as e:  # 다음 실행이 다시 봄
            raise CannotPurge(e.job_code) from None
        self.partly_read += any(":".join(warning.split(":")[:2]) in UNREAD for warning in done.warnings)
        return f"{original.text}\n{done.markdown}"

    @staticmethod
    def _pinned(item: Item) -> None:
        if not item.object_version_id:
            raise CannotPurge("OPS:ORIGINAL_UNPINNED")

    async def _undo_if_still_present(self, item: Item, users: Collection[UUID]) -> None:
        if not await run_to_finish(self.original.has_version, item.lineage, item.object_version_id):
            return
        async with self.conn.transaction():
            await self.conn.execute(UNREMOVE_SQL, users, item.intake_id)
            await self.conn.execute(UNMARK_SQL, item.intake_id)
        self.removed.discard(item.intake_id)

    async def _remove_original(self, item: Item, users: Collection[UUID], *, mark_written: bool = False) -> None:
        self._pinned(item)
        if self.remover is None:
            raise CannotPurge("OPS:PURGE_KEY_MISSING")
        async with lock_offboarding_users(self.conn, users):
            async with self.conn.transaction():
                await lock_accounts(self.conn)
                await self.before_writing()
                await self.conn.execute(MARK_SQL, item.intake_id)
                await self.conn.execute(REMOVED_SQL, users, item.intake_id)
            self.removed.add(item.intake_id)
            if mark_written and self.on_written is not None:
                await self.on_written(item, users)
            try:
                await run_to_finish(self.original.remove, item.lineage, item.object_version_id, self.remover)
            except asyncio.CancelledError:
                await self._undo_if_still_present(item, users)
                raise

    async def _confirm(self, item: Item) -> None:
        """세 곳을 다시 읽어 없는 것을 본 뒤에만 끝난 것(경계 계약 5.5)."""
        if any((await self._in_database(item), await self._archived(item), await self._has_original(item))):
            raise CannotPurge("OPS:STILL_THERE")

    async def record(self, item: Item) -> None:
        """문서 이력 한 줄. `original` 은 폐기가 원본을 지웠으면 true, 저장소에 없다고 사람이 적어 둔 것이면 false."""
        metrics = json.dumps({"trigger": "offboarding", "original": item.intake_id in self.removed})
        await self.conn.execute(DONE_SQL, item.lineage, item.doc_id, item.version_id, item.intake_id, metrics)

    def close(self) -> None:
        for store in filter(None, (self.original, self.archive, self.remover)):
            store.close()


def _archived_texts(kept: list[bytes]) -> list[str]:
    try:
        return [chunk[key] for data in kept for chunk in json.loads(data)["chunks"] for key in ("section_path", "content")]
    except (ValueError, KeyError, TypeError):
        raise CannotPurge("DATA:ARCHIVE_INVALID") from None
