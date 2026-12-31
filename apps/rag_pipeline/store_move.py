"""저장소를 바꿀 때 원본 · 보관본 · 법령 원본을 새 저장소로 옮김(계정 `rag_pipeline`). 앱을 모두 내리고 사람이 한 번 부름.

    python -m rag_pipeline.store_move --to original=file:///mnt/rag/original --to archive=file:///mnt/rag/archive

환경 변수는 지금(옮기기 전) 설정 그대로. 끝나면 새 자리로 바꾸고 띄움. 옛 저장소는 지우지 않음. 되돌릴 때는 설정을 바꾼 채 반대로 한 번 더 부름.
끊겨도 다시 부르면 이어서 함. 감사 · 교체 백업 · 문서 이력은 옮기지 않음(storage/README.md).

    python -m rag_pipeline.store_move gone IT-FIN-001 --by <user_id>            원본을 정말 잃은 문서: 없는 것을 확인하고 DB 에 적음(`document_intake.original_gone_at`)
    python -m rag_pipeline.store_move gone --found IT-FIN-001 --by <user_id>    다시 찾아 저장소에 넣은 문서: 있는 것과 해시를 확인하고 지움
"""
import asyncio
import hashlib
import json
import logging
import sys
from argparse import ArgumentParser
from collections.abc import Iterator, Mapping, Sequence, Set
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import groupby

import asyncpg

from rag_pipeline.config import Config
from rag_pipeline.offboarding.accounts import account_number, purged_originals
from rag_pipeline.reservation_locks import LOCK_SESSION
from rag_pipeline.storage import (
    ArchiveStore,
    OriginalStore,
    Storage,
    StorageDamagedError,
    StorageError,
    StoredVersion,
    archive_key,
    build_original_store,
    is_unpinned,
    open_storage,
    original_key,
    store_uri,
)
from rag_pipeline.store_gone import RECENT, CannotMark, Mark, MoveError, can_mark, confirm_place, mark_gone, recent_missing, write_marks
from rag_pipeline.store_places import PLACES
from rag_shared import logs

log = logging.getLogger(__name__)
SPACES = ("original", "archive", "law")
TICK = timedelta(microseconds=1)
ANY_TYPE = "application/octet-stream"
MISCONFIGURED = 2
AHEAD = timedelta(minutes=1)  # 두 시계의 몇 초 차이는 넘어감. 옮긴 뒤 설정을 바꿔 띄우고 새로 올리기까지는 이보다 오래 걸림

BUSY_SQL = """
SELECT (SELECT count(*) FROM pipeline_job WHERE job_type = 'ingest' AND job_status IN ('reserved', 'pending', 'processing')) AS uploads,
       (SELECT count(*) FROM pg_stat_activity WHERE usename = current_user AND datname = current_database() AND pid <> pg_backend_pid()) AS sessions
"""
# 접수한 원본. 저장소에 없다고 적은 것(`purged`: 퇴사자 폐기로 지웠거나 사람이 확인함)은 없는 것이 맞고, 남아 있어도 옮기지 않음.
# original_gone_at 은 칸이 없는 DB(증분 20261227_11 전)에서도 NULL 로 읽힘: 앱이 먼저 배포돼도 워커가 뜸
ORIGINALS_SQL = """
SELECT i.doc_lineage_key, i.object_version_id, i.file_hash, bool_or(to_jsonb(i) ->> 'original_gone_at' IS NOT NULL) AS purged
FROM document_intake i WHERE i.kind = 'ingest' AND i.object_version_id IS NOT NULL
GROUP BY 1, 2, 3
"""
ARCHIVES_SQL = """
SELECT version_id, chunk_archive_uri, chunk_archive_version_id, chunk_archive_sha256, pii_purged_at FROM document_version WHERE chunk_archive_uri IS NOT NULL
"""
RECENT_ARCHIVES_SQL = """
SELECT version_id, chunk_archive_uri, chunk_archive_version_id FROM document_version
WHERE chunk_archive_version_id IS NOT NULL AND pii_purged_at IS NULL ORDER BY created_at DESC LIMIT $1
"""
LAW_SQL = "SELECT raw_uri FROM law_reference WHERE raw_uri IS NOT NULL UNION SELECT raw_uri FROM data_sync_log WHERE raw_uri IS NOT NULL ORDER BY 1"


async def check_recent_originals(pool, store: OriginalStore, *, timeout_s: float) -> None:
    """워커가 시작할 때: 옮기지 않은(덜 옮긴) 저장소로 설정만 바꾼 것을 막음. 그대로 뜨면 끝난 판을 새 판으로 보아
    그 문서들의 새 업로드가 오류 없이 모두 건너뛰어짐."""
    missing, nothing_here = await recent_missing(pool, store, timeout_s=timeout_s)
    if nothing_here:
        raise RuntimeError(f"최근 게시한 판의 원본이 {store.storage.url} 에 하나도 없습니다({len(missing)}개). 저장소의 자리가 맞는지 먼저 봅니다."
                           " 저장소를 바꿨으면 rag_pipeline.store_move --to 로 먼저 옮깁니다(storage/README.md 3절)")
    if missing:
        documents = " ".join(dict.fromkeys(missing))
        raise RuntimeError(f"최근 게시한 판의 원본 {len(missing)}개가 {store.storage.url} 에 없습니다: {documents}."
                           " 저장소를 바꿨으면 rag_pipeline.store_move --to 로 먼저 옮깁니다."
                           f" 바꾸지 않았고 원본을 정말 잃었으면 python -m rag_pipeline.store_move gone {documents} --by <활성 계정의 user_id>")


async def check_recent_archives(pool, store: ArchiveStore, *, timeout_s: float) -> None:
    """보관본을 옮기며 DB 의 판 ID 를 고쳤는데 설정은 그대로이거나 그 반대인 것을 막음. 그대로 뜨면 있는 보관본을 없다고 하며 되돌리기가 끝남.
    하나라도 있으면 저장소는 맞는 것이고, 없는 것은 잃은 것이라 알리기만 함."""
    lost = []
    rows = await pool.fetch(RECENT_ARCHIVES_SQL, RECENT)
    for version_id, uri, pinned in rows:
        async with asyncio.timeout(timeout_s):
            if not (store.matches_uri(version_id, uri) and await asyncio.to_thread(_is_there, store.storage, archive_key(version_id), pinned)):
                lost.append(str(version_id))
    if rows and len(lost) == len(rows):
        raise RuntimeError(f"최근 판의 보관본이 {store.storage.url} 에 하나도 없습니다({len(lost)}개, 예: {lost[0]})."
                           " 옮긴 보관본의 환경 변수를 바꾸지 않았는지, 옮기지 않고 바꾸지 않았는지 봅니다(storage/README.md 3절)")
    if lost:
        log.warning("최근 판의 보관본 %d개가 저장소에 없음(예: %s). 그 판은 보관본에서 되돌리지 못함", len(lost), lost[0],
                    extra={"event": "worker.archive_missing", "code": "DATA:ARCHIVE_MISSING"})


def _is_there(storage: Storage, key: str, version_id: str) -> bool:
    try:
        return storage.find(key, version_id) is not None
    except StorageDamagedError:  # 있는데 내용이 바뀜. 읽을 때 따로 알림
        return True


def _names(storage: Storage) -> Iterator[tuple[str, list]]:
    return ((key, list(group)) for key, group in groupby(storage.scan(), key=lambda version: version.key))


def _copy(source: Storage, target: Storage, version: StoredVersion, at: datetime | None = None) -> tuple[str | None, str]:
    """하나를 옮기고 되읽음. (새 판 ID, SHA-256). `at` 이 있으면 판 ID 를 그대로 두고 때를 그것으로 함."""
    key, version_id = version.key, None if is_unpinned(version.version_id) else version.version_id
    with source.open(key, version_id) as opened:
        body, stored = opened.read(), opened.stored
    digest = hashlib.sha256(body).hexdigest()
    if at is None:
        new_id = target.put(key, body, digest, media_type=stored.media_type or ANY_TYPE, tag=stored.tag, notes=stored.notes, create_once=True)
    else:
        target.bring(replace(stored, modified=at), body, digest)
        new_id = version_id
    if hashlib.sha256(target.read(key, new_id if at else None)).hexdigest() != digest:
        raise MoveError(f"{key}: 새 저장소에 다른 내용이 있습니다")
    return new_id, digest


def move_versions(source: Storage, target: Storage, purged: Set[tuple[str, str]] = frozenset()) -> dict[tuple[str, str], str]:
    """판이 쌓이는 공간: `purged`(저장소에 없다고 적은 것)를 뺀 모든 판을 오래된 것부터, ID 와 때를 그대로. (이름, 판 ID) → SHA-256.
    이름도 가장 새 판이 오래된 것부터라, 덜 옮긴 저장소로는 `check_recent_originals` 를 지나지 못함."""
    moved, names = {}, sorted(_names(source), key=lambda named: named[1][0].modified)
    _refuse_future([version for _, found in names for version in found if (version.key, version.version_id) not in purged])
    for key, found in names:
        at, versions = None, [version for version in found if (key, version.version_id) not in purged]
        for version in reversed(versions):  # 같은 때의 판도 차례가 남게 한 눈금씩 뒤로
            at = version.modified if at is None else max(version.modified, at + TICK)
            moved[key, version.version_id] = _copy(source, target, version, at)[1]
        wanted = [v.version_id for v in versions]
        if [v.version_id for v in target.versions(key) if v.version_id in wanted] != wanted:
            raise MoveError(f"{key}: 새 저장소의 판 순서가 다릅니다")
    return moved


def _refuse_future(versions: Sequence[StoredVersion]) -> None:
    """앞선 시각을 그대로 옮기면, 시각을 스스로 매기는 저장소(S3)에서는 그 뒤에 올린 판이 옛 판이 되어 건너뛰어짐."""
    limit = datetime.now(timezone.utc) + AHEAD
    if late := [f"{version.key} {version.version_id}" for version in versions if version.modified > limit]:
        raise MoveError(f"시각이 지금보다 뒤인 판이 {len(late)}개 있습니다. storage/README.md 3절대로 시각을 맞춘 뒤 옮깁니다: {', '.join(late[:20])}")


def move_single(source: Storage, target: Storage) -> dict[str, tuple[str, str]]:
    """판이 하나인 공간: 이름마다 하나(지운 표시가 덮은 판도 판 ID 로는 읽히므로 옮김). 이름 → (새 판 ID, SHA-256)"""
    moved = {}
    for key, versions in _names(source):
        new_id, digest = _copy(source, target, versions[0])
        moved[key] = (new_id or target.find(key).version_id, digest)
    return moved


async def _purged_originals(conn, source: Storage, target: Storage) -> Set[tuple[str, str]]:
    """저장소에 없다고 적은 원본. 아직 있으면 알림: 옮긴 뒤에는 아무도 그것을 다시 보지 않음.
    옛 자리에 있는데 폐기한 것이 아니면 잘못 적은 것이라 멈춤: 두고 가면 옛 저장소를 지울 때 잃음."""
    purged = {(original_key(row["doc_lineage_key"]), row["object_version_id"]): row["doc_lineage_key"] for row in await conn.fetch(ORIGINALS_SQL) if row["purged"]}
    removed = {(original_key(lineage), version_id) for lineage, version_id in await purged_originals(conn)}
    for storage in (source, target):
        left = [name for name in sorted(purged) if await asyncio.to_thread(storage.find, *name)]
        if storage is source and (wrong := " ".join(dict.fromkeys(purged[name] for name in left if name not in removed))):
            raise MoveError(f"없다고 적은 원본이 {source.url} 에 있습니다: {wrong}. python -m rag_pipeline.store_move gone --found {wrong} --by <활성 계정의 user_id> 뒤에 다시 옮깁니다")
        if left:
            log.warning("없다고 적은 원본이 %s 에 %d개 남아 있음(예: %s). 옮기지 않음. 퇴사자 폐기로 지울 것이면 사람이 지우고, 다시 찾은 것이면"
                        " store_move gone --found 뒤에 다시 옮김", storage.url, len(left), left[0][0], extra={"event": "store_move.purged_left"})
            print(f"{storage.url} 에 남아 있는, 없다고 적은 원본: " + ", ".join(f"{purged[name]} {name[1]}" for name in left), file=sys.stderr)
    return set(purged)


async def _check_originals(conn, target: Storage, moved: Mapping[tuple[str, str], str]) -> list[tuple[str, str]]:
    """해시가 다르면 멈추고, 어디에도 없는 것의 (문서, 판 ID)를 돌려줌. 되돌리는 것이면 새 자리(옛 저장소)에 이미 있을 수 있음."""
    missing = []
    for row in await conn.fetch(ORIGINALS_SQL):
        if row["purged"]:
            continue
        key, version_id = original_key(row["doc_lineage_key"]), row["object_version_id"]
        digest = moved.get((key, version_id))
        if digest is None and await asyncio.to_thread(target.find, key, version_id):
            digest = hashlib.sha256(await asyncio.to_thread(target.read, key, version_id)).hexdigest()
        if digest is None:
            missing.append((row["doc_lineage_key"], version_id))
        elif digest != row["file_hash"]:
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
        elif pinned and is_unpinned(new_id):
            raise MoveError(f"{key}: 새 저장소가 판 ID 를 주지 않았습니다")
        elif pinned and digest != row["chunk_archive_sha256"]:
            raise MoveError(f"{key}: 고정한 해시와 다릅니다")
        else:
            changes.append((row["version_id"], uri, new_id if pinned else None, row["chunk_archive_uri"], row["chunk_archive_version_id"]))
    return changes, missing


async def _missing_law(conn, old: Storage, target: Storage, moved: Mapping[str, tuple[str, str]]) -> list[str]:
    """DB 가 가리키는데 어디에도 없는 법령 원본. 팩의 법령은 법제처 주소라 여기에 들지 않음."""
    missing = []
    for row in await conn.fetch(LAW_SQL):
        root = next((root for root in (store_uri("law", ""), f"{old.url}/") if row["raw_uri"].startswith(root)), None)
        if root and (key := row["raw_uri"].removeprefix(root)) not in moved and await asyncio.to_thread(target.find, key) is None:
            missing.append(key)
    return missing


async def _write(conn, pins: list[tuple], old_law: str | None) -> None:
    """부르는 쪽 트랜잭션 안에서."""
    await conn.executemany("""
        UPDATE document_version SET chunk_archive_uri = $2, chunk_archive_version_id = $3
        WHERE version_id = $1 AND chunk_archive_uri = $4 AND chunk_archive_version_id IS NOT DISTINCT FROM $5
    """, pins)
    for table in ("law_reference", "data_sync_log") if old_law else ():
        await conn.execute(f"UPDATE {table} SET raw_uri = $2 || substr(raw_uri, length($1) + 1) WHERE starts_with(raw_uri, $1)", old_law, store_uri("law", ""))


async def _stopped(conn) -> None:
    uploads, sessions = await conn.fetchrow(BUSY_SQL)
    if uploads:
        raise MoveError(f"끝나지 않은 업로드가 {uploads}개 있습니다. 업로드를 막고 모두 끝난 뒤에 옮깁니다(예약은 10분 뒤 대조가 정리)")
    if sessions:
        raise MoveError(f"rag_pipeline 의 다른 접속이 {sessions}개 있습니다. 접수 앱 · 워커 · 새벽 작업을 모두 내립니다")


def with_places(cfg: Config, urls: Mapping[str, str]) -> Config:
    return replace(cfg, **{PLACES[space].bucket.lower(): "" for space in urls}, **{PLACES[space].url.lower(): url for space, url in urls.items()})


async def move(conn, cfg: Config, urls: Mapping[str, str], *, accept: Mark | None = None) -> dict[str, int]:
    """공간마다 옮긴 수. `accept` 는 없는 것을 확인했다는 뜻이고, 없는 원본은 그 사람의 이름으로 적음. DB 는 모두 확인한 뒤 마지막에 한 번에 고침."""
    new_cfg = with_places(cfg, urls)
    if same := [space for space in urls if cfg.store_urls.get(space) in (None, new_cfg.store_urls[space])]:
        raise MoveError(f"지금 자리가 없거나 새 자리와 같습니다: {', '.join(same)}")
    if accept and "original" in urls:  # 오래 옮긴 뒤에 적지 못하지 않게 먼저 봄
        await can_mark(conn, accept.by)
    await _stopped(conn)
    counts, missing, gone, pins, old_law = {}, [], [], [], None
    for space in urls:
        source, target = open_storage(cfg, space), open_storage(new_cfg, space)
        try:
            for storage in (source, target):
                await asyncio.to_thread(storage.check)
            if PLACES[space].versioned and not await asyncio.to_thread(target.supports, "versions"):
                raise MoveError(f"{target.url}: 버전 관리가 켜져 있지 않습니다")
            if space == "archive" and not await asyncio.to_thread(target.supports, "pins"):
                raise MoveError(f"{target.url}: 판 ID 를 주지 않습니다(버킷이면 버전 관리를 켬)")
            if space == "original":
                if accept:
                    await confirm_place(conn, OriginalStore(source), accept.all_lost)
                moved = await asyncio.to_thread(move_versions, source, target, await _purged_originals(conn, source, target))
            else:
                moved = await asyncio.to_thread(move_versions if PLACES[space].versioned else move_single, source, target)
            if space == "original":
                gone = await _check_originals(conn, target, moved)
                missing += [" ".join(original) for original in gone]
            elif space == "archive":
                pins, lost = await _archive_pins(conn, source, moved)
                missing += lost
            else:
                old_law = f"{source.url}/"
                missing += await _missing_law(conn, source, target, moved)
        finally:
            source.close()
            target.close()
        counts[space] = len(moved)
        log.info("%s 을(를) 옮김", space, extra={"event": "store_move.copied", "key": space})
    if missing and not accept:
        raise MoveError(f"DB 에는 있고 지금 저장소에 없는 것이 {len(missing)}개 있습니다. 까닭을 확인한 뒤 --accept-missing 으로 다시 부릅니다: "
                        + ", ".join(missing[:20]))
    await _stopped(conn)
    if gone and accept.by is None:
        raise CannotMark(f"없는 원본 {len(gone)}개를 적을 사람이 필요합니다. --by 를 더해 다시 부릅니다")
    async with conn.transaction():
        if gone:
            await write_marks(conn, gone, accept, "move")
        await _write(conn, pins, old_law)
    if gone:
        log.warning("원본 %d개를 저장소에 없는 것으로 적음", len(gone), extra={"event": "store_move.original_gone"})
    return counts


def _place(text: str) -> tuple[str, str]:
    space, _, url = text.partition("=")
    if space not in SPACES or not url:
        raise ValueError(text)
    return space, url


async def _mark(conn, cfg: Config, documents: Sequence[str], mark: Mark) -> int:
    with closing(build_original_store(cfg)) as store:
        for doc_id, version_id in await mark_gone(conn, store, documents, mark):
            print(f"{doc_id} {version_id}: 원본이 {'다시 있음' if mark.found else '없음'}")
    return 0


async def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description="저장소를 바꿀 때 원본 · 보관본 · 법령 원본을 옮김")
    parser.add_argument("--to", action="append", type=_place, metavar="<공간>=<주소>", help=f"공간: {', '.join(SPACES)}")
    parser.add_argument("--accept-missing", action="store_true", help="지금 저장소에도 없는 것을 확인했음. 없는 원본은 DB 에 그렇게 적음")
    gone = parser.add_subparsers(dest="command").add_parser("gone", help="저장소에 정말 없는 원본을 DB 에 적음")
    gone.add_argument("documents", nargs="+", metavar="<문서 번호>")
    gone.add_argument("--found", action="store_true", help="다시 찾아 저장소에 넣었음: 적은 것을 지움")
    for command in (parser, gone):
        command.add_argument("--by", type=account_number, required=command is gone, metavar="<계정 번호>",
                             help="적는 사람의 user_id(활성 계정). 감사에 남음. --accept-missing 은 적을 원본이 있을 때 필요함")
        command.add_argument("--all-lost", metavar="<저장소 주소>", help="최근 원본이 하나도 없는데 자리는 맞음: 지금 저장소의 주소를 다시 적음")
    args = parser.parse_args(argv)
    if (args.command is None) == (args.to is None) or (args.command and args.accept_missing):
        parser.error("--to 나 gone 가운데 하나만 적습니다")
    logs.setup("rag_pipeline_store_move")
    try:
        cfg = Config.from_env()
        conn = await asyncpg.connect(cfg.database_url, server_settings=LOCK_SESSION)
        try:
            if args.command:
                return await _mark(conn, cfg, args.documents, Mark(args.by, args.found, args.all_lost))
            counts = await move(conn, cfg, dict(args.to), accept=Mark(args.by, all_lost=args.all_lost) if args.accept_missing else None)
        finally:
            await conn.close()
    except CannotMark as exc:
        print(exc, file=sys.stderr)
        return MISCONFIGURED
    except (MoveError, StorageError, RuntimeError, ValueError) as exc:
        print(f"{'적지' if args.command else '옮기지'} 못함: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"moved": counts}, ensure_ascii=False))
    print("이제 환경 변수를 바꾸고 띄웁니다: " + ", ".join(f"{PLACES[s].url}={url}({PLACES[s].bucket} 은 비움)" for s, url in args.to))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
