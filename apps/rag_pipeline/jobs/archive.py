"""분기 이관(계정 `rag_batch`): 보관 분기를 넘은 감사 · 신고의 파티션을 Parquet 으로 장기 감사 공간에 옮기고, 되읽어 같은 것을 확인한 뒤에만 뗌.

끊긴 자리에서 이어짐: 확인 기록이 없으면 다시 올리고, 있으면 파일과 DB 를 다시 견준 뒤 뗌. 뗀 표를 지우는 것은 DBA.
"""
import asyncio
import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import asyncpg

from rag_pipeline.jobs import JobConfigError, job_config, job_setting
from rag_pipeline.jobs.cleanup import check_partition_owner
from rag_pipeline.jobs.quarters import Quarter, count_quarter, keep_from, read_quarters, stray_rows, unfinished_feedback, write_quarter
from rag_pipeline.parquet_file import Content, count_content
from rag_pipeline.storage import AuditArchive, StorageError, VersionRef, build_audit_archive, storage_error_name
from rag_shared.audit import RETENTION_TABLES

log = logging.getLogger(__name__)

AUDIT, FEEDBACK = RETENTION_TABLES
FOLDERS = {AUDIT: "audit", FEEDBACK: "feedback"}  # 경계 계약 4.11
DETACH_LOCK_TIMEOUT = "3s"  # 떼려고 기다리는 동안 뒤에 온 로그인 · 답변의 감사도 줄을 서므로 짧게 물러남
SAVE_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ($1, $2::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""
# DBA 가 지울 차례가 지난 뗀 표
LEFT_SQL = """
SELECT c.relname FROM pipeline_checkpoint p JOIN pg_catalog.pg_class c ON 'parquet_archive_' || c.relname = p.pipeline_name
WHERE c.relnamespace = 'public'::regnamespace AND NOT c.relispartition AND p.last_processed_at < now() - interval '7 days' ORDER BY 1
"""


class NotTheSame(ValueError):
    """파일이나 DB 의 줄이 확인한 것과 다름."""


@dataclass(frozen=True)
class Record:
    """확인 기록. 떼는 함수는 `row_count_verified` 만 봄."""
    uri: str
    version_id: str
    rows: int
    content_sha256: str
    locked_until: str | None
    row_count_verified: bool = True

    @property
    def ref(self) -> VersionRef:
        return VersionRef(self.uri, self.version_id)

    @property
    def content(self) -> Content:
        return Content(self.rows, self.content_sha256)


@dataclass(frozen=True)
class Draft:
    """옮기는 중인 분기: DB 에서 센 내용과 임시 폴더."""
    found: Quarter
    content: Content
    folder: Path

    @property
    def key(self) -> str:
        return f"{FOLDERS[self.found.table]}/{self.found.name}.parquet"


def _checkpoint(found: Quarter) -> str:
    return f"parquet_archive_{found.partition}"


async def _saved(conn, found: Quarter) -> Record | None:
    text = await conn.fetchval("SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = $1", _checkpoint(found))
    fields = json.loads(text) if text else {}
    return Record(**fields) if fields.get("row_count_verified") else None


async def _confirm(archive: AuditArchive, ref: VersionRef, draft: Draft) -> Record:
    """올린 판을 다시 받아 줄마다 세고 DB 의 것과 견줌."""
    path, content = draft.folder / "back.parquet", draft.content
    stored = await asyncio.to_thread(archive.fetch, ref, path, draft.found.hi)
    if await asyncio.to_thread(count_content, path) != content:
        raise NotTheSame("올린 파일의 줄이 DB 와 다릅니다")
    return Record(ref.uri, ref.version_id, content.rows, content.sha256, stored.locked_until and stored.locked_until.isoformat())


async def _reuse(archive: AuditArchive, draft: Draft) -> Record | None:
    """올린 뒤 기록하기 앞에서 끊겼으면 그 파일을 씀: 잠근 파일은 지울 수 없어 다시 올리면 3년 동안 둘이 됨."""
    ref = await asyncio.to_thread(archive.latest, draft.key)
    try:
        return ref and await _confirm(archive, ref, draft)
    except ValueError:
        return None


async def _store(conn, archive: AuditArchive, found: Quarter, folder: Path) -> None:
    path = folder / "quarter.parquet"
    path.touch(mode=0o600)
    draft = Draft(found, await write_quarter(conn, found, path), folder)
    record = await _reuse(archive, draft)
    if record is None:
        ref = await asyncio.to_thread(archive.put, draft.key, path, await conn.fetchval("SELECT now()"))
        record = await _confirm(archive, ref, draft)
    await conn.execute(SAVE_SQL, _checkpoint(found), json.dumps(asdict(record)))


async def _detach(conn, found: Quarter, content: Content) -> None:
    async with conn.transaction():
        await conn.execute(f"SET LOCAL lock_timeout = '{DETACH_LOCK_TIMEOUT}'")
        if await count_quarter(conn, found) != content:
            raise NotTheSame("확인한 뒤에 DB 의 줄이 바뀌었습니다")
        await conn.fetchval("SELECT fn_detach_archived_partition($1, $2)", found.table, found.name)


async def _move(conn, archive: AuditArchive, found: Quarter) -> int:
    """옮긴 줄 수."""
    with tempfile.TemporaryDirectory(prefix="rag-archive-") as name:  # 0700, 실패해도 지움
        folder = Path(name)
        if (record := await _saved(conn, found)) is None:
            await _store(conn, archive, found, folder)
            record = await _saved(conn, found)
        else:
            await _confirm(archive, record.ref, Draft(found, record.content, folder))
    await _detach(conn, found, record.content)
    return record.rows


async def _try_move(conn, archive: AuditArchive, found: Quarter, tally) -> bool:
    try:
        rows = await _move(conn, archive, found)
    except ValueError as e:  # 줄 · 잠금 · 주소가 다르거나 깨진 파일. 낡은 확인이 남아 떼지 않게 하고 다음 실행이 다시 올림
        await conn.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || '{\"row_count_verified\": false}', last_processed_at = now()"
                           " WHERE pipeline_name = $1", _checkpoint(found))
        code = type(e).__name__
    except (asyncpg.LockNotAvailableError, asyncpg.DeadlockDetectedError) as e:
        code = e.sqlstate
    except StorageError as e:
        code = storage_error_name(e)
    else:
        tally.done += 1
        log.info("%s 의 %d줄을 옮기고 뗌", found.partition, rows, extra={"event": "archive.quarter_moved"})
        return True
    tally.failed += 1
    log.warning("%s 을 옮기지 못함. 다음 실행이 이어서 함", found.partition, extra={"event": "archive.quarter_failed", "code": code})
    return False


async def _report_left(conn, before: datetime, tally) -> None:
    for table in RETENTION_TABLES:
        if rows := await stray_rows(conn, table, before):
            tally.failed += 1
            log.error("보관 분기를 넘은 %d줄이 %s_default 에 있어 옮기지 못함", rows, table, extra={"event": "archive.stray_rows"})
    if left := [row["relname"] for row in await conn.fetch(LEFT_SQL)]:
        log.warning("뗀 지 7일이 넘은 표가 남아 있음(DBA 가 지움): %s", ", ".join(left), extra={"event": "archive.detached_left"})


async def _movable(conn, found: Quarter, policy) -> bool:
    """처리가 끝나지 않은 신고가 있으면 떼지 않음: 검수 화면에서 끝낼 수 없게 됨."""
    waiting = await unfinished_feedback(conn, found, policy) if found.table == FEEDBACK else 0
    if waiting:
        log.warning("처리가 끝나지 않은 신고 %d건이 있어 %s 을 남겨 둠", waiting, found.partition, extra={"event": "archive.feedback_open"})
    return not waiting


def _open_archive() -> AuditArchive:
    try:
        return build_audit_archive(job_config())
    except (ValueError, RuntimeError) as e:  # 자리가 없거나, 지울 수 없게 지키지 못하는 저장소
        raise JobConfigError(str(e)) from None


async def _move_all(conn, archive: AuditArchive, due: list[Quarter], tally) -> None:
    audit_stopped = False  # 가운데 분기가 비면 그 앞뒤를 묻는 감사 조회가 거절되므로 앞이 막히면 뒤도 두고 감
    for found in due:
        is_audit = found.table == AUDIT
        if not (is_audit and audit_stopped):
            audit_stopped |= not await _try_move(conn, archive, found, tally) and is_audit


async def archive_quarters(conn, tally) -> None:
    keep = (await job_setting(conn, "retention_policy")).audit_db_keep_quarters
    before = await keep_from(conn, keep)
    due = [q for table in RETENTION_TABLES for q in await read_quarters(conn, table) if q.lo < before]
    await _report_left(conn, before, tally)
    policy = await job_setting(conn, "feedback_policy")
    due = [q for q in due if await _movable(conn, q, policy)]
    if not due:  # 첫 한 해에는 저장소를 정하지 않아도 됨
        return
    await check_partition_owner(conn)
    archive = await asyncio.to_thread(_open_archive)
    try:
        await _move_all(conn, archive, due, tally)
    finally:
        archive.close()
