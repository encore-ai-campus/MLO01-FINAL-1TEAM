"""저장소를 바꿀 때 원본 · 보관본 · 법령 원본을 새 저장소로 옮김(계정 `rag_pipeline`). 앱을 모두 내리고 사람이 한 번 부름.

    python -m rag_pipeline.store_move --to original=file:///mnt/rag/original --to archive=file:///mnt/rag/archive

환경 변수는 지금(옮기기 전) 설정 그대로. 끝나면 새 자리로 바꾸고 띄움. 옛 저장소는 지우지 않음. 되돌릴 때는 설정을 바꾼 채 반대로 한 번 더 부름.
끊겨도 다시 부르면 이어서 함. 감사 · 교체 백업 · 문서 이력은 옮기지 않음(storage/README.md).
"""
import asyncio
import hashlib
import json
import logging
import sys
from argparse import ArgumentParser
from collections.abc import Iterator, Mapping, Set
from dataclasses import replace
from datetime import timedelta
from itertools import groupby

import asyncpg

from rag_pipeline.config import Config
from rag_pipeline.reservation_locks import LOCK_SESSION
from rag_pipeline.storage import OriginalStore, Storage, StorageError, archive_key, open_storage, original_key, store_uri
from rag_pipeline.store_places import PLACES
from rag_shared import logs

log = logging.getLogger(__name__)
SPACES = ("original", "archive", "law")
TICK = timedelta(microseconds=1)
ANY_TYPE = "application/octet-stream"
RECENT = 10

BUSY_SQL = """
SELECT (SELECT count(*) FROM pipeline_job WHERE job_type = 'ingest' AND job_status IN ('reserved', 'pending', 'processing')) AS uploads,
       (SELECT count(*) FROM pg_stat_activity WHERE usename = current_user AND datname = current_database() AND pid <> pg_backend_pid()) AS sessions
"""
# 접수한 원본. 퇴사자 폐기로 지운 것(`purged`)은 없는 것이 맞고, 남아 있어도 옮기지 않음. 칸이 없는 DB(증분 20261229_01 앞)에서도 읽힘
ORIGINALS_SQL = """
SELECT doc_lineage_key, object_version_id, file_hash, bool_or(to_jsonb(i) ->> 'original_purged_at' IS NOT NULL) AS purged
FROM document_intake i WHERE kind = 'ingest' AND object_version_id IS NOT NULL
GROUP BY 1, 2, 3
"""
ARCHIVES_SQL = """
SELECT version_id, chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256, pii_purged_at FROM document_version WHERE chunk_archive_uri IS NOT NULL
"""
RECENT_SQL = """
SELECT i.doc_lineage_key, i.object_version_id FROM document_version v JOIN document_intake i ON i.intake_id = v.source_intake_id
WHERE v.version_status IN ('active', 'archived') AND to_jsonb(i) ->> 'original_purged_at' IS NULL AND i.object_version_id IS NOT NULL
ORDER BY v.created_at DESC LIMIT $1
"""


class MoveError(Exception):
    """옮기지 않았거나 덜 옮김. DB 는 바뀌지 않음."""


async def check_recent_originals(pool, store: OriginalStore, *, timeout_s: float) -> None:
    """워커가 시작할 때: 옮기지 않은(덜 옮긴) 저장소로 설정만 바꾼 것을 막음. 그대로 뜨면 끝난 판을 새 판으로 보아
    그 문서들의 새 업로드가 오류 없이 모두 건너뛰어짐."""
    missing = []
    for doc_id, version_id in await pool.fetch(RECENT_SQL, RECENT):
        async with asyncio.timeout(timeout_s):
            if not await asyncio.to_thread(store.has_version, doc_id, version_id):
                missing.append(doc_id)
    if missing:
        raise RuntimeError(f"최근 게시한 판의 원본이 {store.storage.url} 에 없습니다({len(missing)}개, 예: {missing[0]})."
                           " 저장소를 바꿨으면 rag_pipeline.store_move 로 먼저 옮깁니다")


def _names(storage: Storage) -> Iterator[tuple[str, list]]:
    for key, group in groupby(storage.scan(), key=lambda version: version.key):
        yield key, list(group)


def _copy(source: Storage, target: Storage, key: str, version_id: str | None, **how) -> tuple[str | None, str]:
    """하나를 옮기고 되읽음. (새 판 ID, SHA-256)"""
    with source.open(key, version_id) as opened:
        body, stored = opened.read(), opened.stored
    digest = hashlib.sha256(body).hexdigest()
    new_id = target.put(key, body, digest, media_type=stored.media_type or ANY_TYPE, tag=stored.tag, notes=stored.notes, **how)
    if hashlib.sha256(target.read(key, version_id if "keep" in how else None)).hexdigest() != digest:
        raise MoveError(f"{key}: 새 저장소에 다른 내용이 있습니다")
    return new_id, digest


def move_versions(source: Storage, target: Storage, purged: Set[tuple[str, str]] = frozenset()) -> dict[tuple[str, str], str]:
    """판이 쌓이는 공간: `purged`(퇴사자 폐기로 지운 것)를 뺀 모든 판을 오래된 것부터, ID 와 때를 그대로. (이름, 판 ID) → SHA-256.
    가장 새 판이 마지막이라, 덜 옮긴 저장소로는 `check_recent_originals` 를 지나지 못함."""
    moved = {}
    for key, found in _names(source):
        at, versions = None, [version for version in found if (key, version.version_id) not in purged]
        for version in reversed(versions):  # 같은 때의 판도 차례가 남게 한 눈금씩 뒤로
            at = version.modified if at is None else max(version.modified, at + TICK)
            moved[key, version.version_id] = _copy(source, target, key, version.version_id, keep=replace(version, modified=at))[1]
        wanted = [v.version_id for v in versions]
        if [v.version_id for v in target.versions(key) if v.version_id in wanted] != wanted:
            raise MoveError(f"{key}: 새 저장소의 판 순서가 다릅니다")
    return moved


def move_single(source: Storage, target: Storage) -> dict[str, tuple[str, str]]:
    """판이 하나인 공간: 이름마다 하나. 이름 → (새 판 ID, SHA-256)"""
    moved = {}
    for key, _ in _names(source):
        new_id, digest = _copy(source, target, key, None, create_once=True)
        moved[key] = (new_id or target.find(key).version_id, digest)
    return moved


async def _purged_originals(conn, *storages: Storage) -> Set[tuple[str, str]]:
    """폐기로 지웠다고 적은 원본. 아직 있는 저장소가 있으면 알림: 옮긴 뒤의 폐기 작업은 그것을 다시 보지 않음."""
    purged = {(original_key(row["doc_lineage_key"]), row["object_version_id"]) for row in await conn.fetch(ORIGINALS_SQL) if row["purged"]}
    for storage in storages:
        if left := [key for key, version_id in sorted(purged) if await asyncio.to_thread(storage.find, key, version_id)]:
            log.warning("퇴사자 폐기로 지워야 할 원본이 %s 에 %d개 남아 있음. 옮기지 않으므로 사람이 지워야 함(예: %s)", storage.url, len(left), left[0],
                        extra={"event": "store_move.purged_left"})
    return purged


async def _check_originals(conn, moved: Mapping[tuple[str, str], str]) -> list[str]:
    """해시가 다르면 멈추고, 어디에도 없는 것의 이름을 돌려줌."""
    missing = []
    for row in await conn.fetch(ORIGINALS_SQL):
        digest = moved.get((original_key(row["doc_lineage_key"]), row["object_version_id"]))
        if digest is None and not row["purged"]:
            missing.append(f"{row['doc_lineage_key']} {row['object_version_id']}")
        elif digest not in (None, row["file_hash"]):
            raise MoveError(f"{row['doc_lineage_key']} {row['object_version_id']}: 접수할 때의 해시와 다릅니다")
    return missing


async def _archive_pins(conn, old: Storage, moved: Mapping[str, tuple[str, str]]) -> tuple[list[tuple], list[str]]:
    """(고칠 줄, 없는 보관본). 다른 버킷을 가리키던 줄은 지금처럼 거절되게 그대로 둠."""
    changes, missing = [], []
    for row in await conn.fetch(ARCHIVES_SQL):
        key = archive_key(row["version_id"])
        uri, pinned = store_uri("archive", key), row["chunk_archive_version_id"] is not None
        if row["chunk_archive_uri"] not in (uri, f"{old.url}/{key}"):
            continue
        new_id, digest = moved.get(key, (None, None))
        if new_id is None:
            if pinned and row["pii_purged_at"] is None:
                missing.append(key)
        elif pinned and digest != row["chunk_archive_sha256"]:
            raise MoveError(f"{key}: 고정한 해시와 다릅니다")
        else:
            changes.append((row["version_id"], uri, new_id if pinned else None, row["chunk_archive_uri"], row["chunk_archive_version_id"]))
    return changes, missing


async def _write(conn, pins: list[tuple], old_law: str | None) -> None:
    async with conn.transaction():
        await conn.executemany("""
            UPDATE document_version SET chunk_archive_uri = $2, chunk_archive_version_id = $3
            WHERE version_id = $1 AND chunk_archive_uri = $4 AND chunk_archive_version_id IS NOT DISTINCT FROM $5
        """, pins)
        for table in ("law_reference", "data_sync_log") if old_law else ():
            await conn.execute(f"UPDATE {table} SET raw_uri = $2 || substr(raw_uri, length($1) + 1) WHERE starts_with(raw_uri, $1)",
                               old_law, store_uri("law", ""))


async def _stopped(conn) -> None:
    uploads, sessions = await conn.fetchrow(BUSY_SQL)
    if uploads:
        raise MoveError(f"끝나지 않은 업로드가 {uploads}개 있습니다. 업로드를 막고 모두 끝난 뒤에 옮깁니다(예약은 10분 뒤 대조가 정리)")
    if sessions:
        raise MoveError(f"rag_pipeline 의 다른 접속이 {sessions}개 있습니다. 접수 앱 · 워커 · 새벽 작업을 모두 내립니다")


def with_places(cfg: Config, urls: Mapping[str, str]) -> Config:
    changes = {}
    for space, url in urls.items():
        changes |= {PLACES[space].bucket.lower(): "", PLACES[space].url.lower(): url}
    return replace(cfg, **changes)


async def move(conn, cfg: Config, urls: Mapping[str, str], *, accept_missing: bool = False) -> dict[str, int]:
    """공간마다 옮긴 수. DB 는 모두 확인한 뒤 마지막에 한 번에 고침."""
    new_cfg = with_places(cfg, urls)
    if same := [space for space in urls if cfg.store_urls.get(space) in (None, new_cfg.store_urls[space])]:
        raise MoveError(f"지금 자리가 없거나 새 자리와 같습니다: {', '.join(same)}")
    await _stopped(conn)
    counts, missing, pins, old_law = {}, [], [], None
    for space in urls:
        source, target = open_storage(cfg, space), open_storage(new_cfg, space)
        try:
            for storage in (source, target):
                await asyncio.to_thread(storage.check)
            if PLACES[space].versioned and not await asyncio.to_thread(target.supports, "versions"):
                raise MoveError(f"{target.url}: 버전 관리가 켜져 있지 않습니다")
            if space == "original":
                moved = await asyncio.to_thread(move_versions, source, target, await _purged_originals(conn, source, target))
            else:
                moved = await asyncio.to_thread(move_versions if PLACES[space].versioned else move_single, source, target)
            if space == "original":
                missing += await _check_originals(conn, moved)
            elif space == "archive":
                pins, lost = await _archive_pins(conn, source, moved)
                missing += lost
            else:
                old_law = f"{source.url}/"
        finally:
            source.close()
            target.close()
        counts[space] = len(moved)
        log.info("%s 을(를) 옮김", space, extra={"event": "store_move.copied", "key": space})
    if missing and not accept_missing:
        raise MoveError(f"DB 에는 있고 지금 저장소에 없는 것이 {len(missing)}개 있습니다. 까닭을 확인한 뒤 --accept-missing 으로 다시 부릅니다: "
                        + ", ".join(missing[:20]))
    await _stopped(conn)
    await _write(conn, pins, old_law)
    return counts


def _place(text: str) -> tuple[str, str]:
    space, _, url = text.partition("=")
    if space not in SPACES or not url:
        raise ValueError(text)
    return space, url


async def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description="저장소를 바꿀 때 원본 · 보관본 · 법령 원본을 옮김")
    parser.add_argument("--to", action="append", required=True, type=_place, metavar="<공간>=<주소>", help=f"공간: {', '.join(SPACES)}")
    parser.add_argument("--accept-missing", action="store_true", help="지금 저장소에도 없는 것을 확인했음")
    args = parser.parse_args(argv)
    logs.setup("rag_pipeline_store_move")
    try:
        cfg = Config.from_env()
        conn = await asyncpg.connect(cfg.database_url, server_settings=LOCK_SESSION)
        try:
            counts = await move(conn, cfg, dict(args.to), accept_missing=args.accept_missing)
        finally:
            await conn.close()
    except (MoveError, StorageError, RuntimeError, ValueError) as exc:
        print(f"옮기지 못함: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"moved": counts}, ensure_ascii=False))
    print("이제 환경 변수를 바꾸고 띄웁니다: " + ", ".join(f"{PLACES[s].url}={url}({PLACES[s].bucket} 은 비움)" for s, url in args.to))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
