"""저장소에 정말 없는 원본을 DB 에 적음(`document_intake.original_gone_at`). 원본이 있다고 여기는 자리(워커의 시작 확인 · 판의 차례, 이관)가 모두 그것을 봄.
부르는 명령은 `python -m rag_pipeline.store_move gone`."""
import asyncio
import hashlib
import logging
from collections.abc import Mapping, Sequence

from rag_pipeline.storage import OriginalStore, original_key

log = logging.getLogger(__name__)

RECENT = 10
RECENT_SQL = """
SELECT i.doc_lineage_key, i.object_version_id FROM document_version v JOIN document_intake i ON i.intake_id = v.source_intake_id
WHERE v.version_status IN ('active', 'archived') AND to_jsonb(i) ->> 'original_gone_at' IS NULL AND i.object_version_id IS NOT NULL
ORDER BY v.created_at DESC LIMIT $1
"""
# 문서 하나의 접수. `redacted` 는 퇴사자 폐기로 글을 지운 판의 원본이라 다시 있는 것으로 돌리지 않음
INTAKES_SQL = """
SELECT i.object_version_id, i.file_hash, bool_or(i.original_gone_at IS NOT NULL) AS gone, bool_or(v.pii_purged_at IS NOT NULL) AS redacted
FROM document_intake i LEFT JOIN document_version v ON v.source_intake_id = i.intake_id
WHERE i.kind = 'ingest' AND i.object_version_id IS NOT NULL AND i.doc_lineage_key = $1
GROUP BY 1, 2 ORDER BY 1
"""
GONE_SQL = """
UPDATE document_intake SET original_gone_at = CASE WHEN $3 THEN now() END
WHERE kind = 'ingest' AND doc_lineage_key = $1 AND object_version_id = $2 AND (original_gone_at IS NULL) = $3
"""


class MoveError(Exception):
    """옮기지 않았거나 덜 옮김, 또는 적을 것이 아님. DB 는 바뀌지 않음."""


class NotMigrated(Exception):
    """적을 칸이 아직 없는 DB."""


async def can_mark(conn) -> None:
    if not await conn.fetchval("SELECT EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'document_intake'::regclass"
                               " AND attname = 'original_gone_at' AND NOT attisdropped)"):
        raise NotMigrated("원본이 없다고 적을 칸이 DB 에 없습니다. 증분 20261227_11 을 먼저 넣습니다")


async def recent_missing(conn, store: OriginalStore, *, timeout_s: float | None = None) -> tuple[list[str], bool]:
    """최근 게시한 판 가운데 원본이 이 자리에 없는 것의 문서, 그리고 하나도 없는지. 하나도 없으면 잃은 것이 아니라 자리가 틀린 것으로 봄."""
    rows, missing = await conn.fetch(RECENT_SQL, RECENT), []
    for doc_id, version_id in rows:
        async with asyncio.timeout(timeout_s):
            if not await asyncio.to_thread(store.has_version, doc_id, version_id):
                missing.append(doc_id)
    return missing, bool(rows) and len(missing) == len(rows)


async def confirm_place(conn, store: OriginalStore, all_lost: str | None) -> None:
    """없다고 적기 전에. 정말 모두 잃었으면 저장소의 주소(`all_lost`)를 그대로 다시 적어야 지나감."""
    _, nothing_here = await recent_missing(conn, store)
    if nothing_here and all_lost != store.storage.url:
        raise MoveError(f"최근 게시한 판의 원본이 {store.storage.url} 에 하나도 없습니다. 저장소의 자리가 맞는지 먼저 봅니다."
                        " 자리가 맞고 원본을 모두 잃은 것이면 --all-lost 에 그 주소를 다시 적습니다")


async def mark_gone(conn, store: OriginalStore, documents: Sequence[str], *, found: bool = False, all_lost: str | None = None) -> list[tuple[str, str]]:
    """저장소에 정말 없는 판만 없다고 적고, `found` 면 다시 있는 판만 지움. 적은 (문서, 판 ID). 하나라도 틀리면 아무것도 적지 않음."""
    await can_mark(conn)
    await asyncio.to_thread(store.check)
    if not found:
        await confirm_place(conn, store, all_lost)
    chosen = []
    for doc_id in documents:
        rows = await conn.fetch(INTAKES_SQL, doc_id)
        if not rows:
            raise MoveError(f"{doc_id}: 접수 기록이 없습니다")
        here = set(await asyncio.to_thread(store.versions, doc_id))
        picked = [row for row in rows if row["gone"] == found
                  and (row["object_version_id"] in here or await asyncio.to_thread(store.has_version, doc_id, row["object_version_id"])) == found]
        if not picked:
            raise MoveError(f"{doc_id}: " + ("없다고 적은 원본 가운데 지금 저장소에 있는 것이 없습니다" if found
                                             else f"원본이 {store.storage.url} 에 모두 있거나 이미 없다고 적었습니다"))
        if found:
            await _check_found(store, doc_id, picked)
        chosen += [(doc_id, row["object_version_id"]) for row in picked]
    async with conn.transaction():
        await conn.executemany(GONE_SQL, [(*original, not found) for original in chosen])
    log.warning("원본 %d개를 저장소에 %s 것으로 적음", len(chosen), "다시 있는" if found else "없는",
                extra={"event": "store_move.original_found" if found else "store_move.original_gone"})
    return chosen


async def _check_found(store: OriginalStore, doc_id: str, rows: Sequence[Mapping]) -> None:
    for row in rows:
        if row["redacted"]:
            raise MoveError(f"{doc_id} {row['object_version_id']}: 퇴사자 폐기로 글을 지운 판입니다. 원본을 저장소에서 지웁니다")
        data = await asyncio.to_thread(store.storage.read, original_key(doc_id), row["object_version_id"])
        if hashlib.sha256(data).hexdigest() != row["file_hash"]:
            raise MoveError(f"{doc_id} {row['object_version_id']}: 접수할 때의 해시와 다릅니다")
