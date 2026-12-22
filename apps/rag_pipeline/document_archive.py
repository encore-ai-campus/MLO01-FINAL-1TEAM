"""Immutable old-version chunks and the version-number retention rule."""
import asyncio
import base64
import hashlib
import json
import logging
from dataclasses import dataclass

from botocore.exceptions import ChecksumError, ClientError, FlexibleChecksumError
from pydantic import ValidationError

from rag_pipeline.chunk_history import purgeable_archived_predicate, read_retention, retention_args
from rag_pipeline.config import DEFAULT_ARCHIVE_IO_TIMEOUT_S
from rag_pipeline.reconcile import RECONCILE_PERIOD_S
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock, connection_lost

log = logging.getLogger(__name__)
ARCHIVE_IO_TIMEOUT_S = DEFAULT_ARCHIVE_IO_TIMEOUT_S
VERSIONS_SQL = """
SELECT version_id, doc_version, version_status, fn_parse_doc_version_key(doc_version) AS version_key,
       effective_to
FROM document_version WHERE doc_id=$1
ORDER BY version_key DESC, created_at DESC
"""
CHUNKS_SQL = """
SELECT chunk_id, chunk_index, section_path, content FROM chunk_history
WHERE version_id=$1 AND doc_id=$2 ORDER BY chunk_index, chunk_id
"""
# $1 문서, $2 · $3 보존 판 수 · 연수(retention_args)
ARCHIVE_CANDIDATES_SQL = f"""
SELECT v.version_id, v.doc_version
FROM document_version v
JOIN document d ON d.doc_id=v.doc_id
WHERE v.doc_id=$1 AND v.pii_purged_at IS NULL AND v.chunk_archive_uri IS NULL
  AND ({purgeable_archived_predicate(2)})
  AND EXISTS (SELECT 1 FROM chunk_history c WHERE c.version_id=v.version_id AND c.doc_id=v.doc_id)
"""


@dataclass(frozen=True)
class StoredArchive:
    data: bytes
    object_version: str
    sha256: str


def predecessor(current, versions):
    if current is None:
        return None
    return next((row for row in versions if row["version_status"] == "archived" and
                 row["version_key"] < current["version_key"]), None)


def object_key(version_id):
    return f"content/{version_id}.json"


def archive_uri(bucket, version_id):
    return f"s3://{bucket}/{object_key(version_id)}"


def _checksum(sha256: str) -> str:
    return base64.b64encode(bytes.fromhex(sha256)).decode()


async def require_versioning(s3, bucket, *, timeout_s: float | None = None):
    io_timeout = ARCHIVE_IO_TIMEOUT_S if timeout_s is None else timeout_s
    async with asyncio.timeout(io_timeout):
        config = await asyncio.to_thread(s3.get_bucket_versioning, Bucket=bucket)
    if config.get("Status") != "Enabled":
        raise RuntimeError("CHUNK_ARCHIVE_BUCKET must have versioning enabled")


def read_archive(s3, bucket, version_id, object_version=None, expected_sha256=None):
    params = {"Bucket": bucket, "Key": object_key(version_id), "ChecksumMode": "ENABLED"}
    if object_version:
        params["VersionId"] = object_version
    result = s3.get_object(**params)
    try:
        with result["Body"] as body:
            data = body.read()
    except (ChecksumError, FlexibleChecksumError):
        raise ValueError("Archive checksum differs") from None
    version = result.get("VersionId")
    sha256 = hashlib.sha256(data).hexdigest()
    if (not version or version == "null" or (object_version and version != object_version)
            or (expected_sha256 is not None and sha256 != expected_sha256)
            or len(data) != result["ContentLength"] or _checksum(sha256) != result.get("ChecksumSHA256")):
        raise ValueError("Archive object identity or checksum differs")
    return StoredArchive(data, version, sha256)


def _validate_chunks(chunks, doc_id, doc_version):
    if not isinstance(chunks, list) or not 0 < len(chunks) <= 999:
        raise ValueError("Invalid archive chunk count")
    for index, chunk in enumerate(chunks, start=1):
        if (not isinstance(chunk, dict) or type(chunk.get("chunk_index")) is not int
                or chunk["chunk_index"] != index or chunk.get("chunk_id") != f"{doc_id}::{doc_version}::c{index:03d}"
                or not all(isinstance(chunk.get(k), str) and "\0" not in chunk[k] for k in ("section_path", "content"))):
            raise ValueError("Archive chunk identity or content differs")


def archive_chunks(data, version_id, doc_id, doc_version):
    document = json.loads(data)
    if not isinstance(document, dict) or (
        document.get("version_id"), document.get("doc_id"), document.get("doc_version")
    ) != (str(version_id), doc_id, doc_version):
        raise ValueError("Archive version identity differs")
    chunks = document.get("chunks")
    _validate_chunks(chunks, doc_id, doc_version)
    return chunks


async def _locked_snapshot(conn, doc_id, version_id, retention):
    if not await conn.fetchval("SELECT 1 FROM document WHERE doc_id=$1 FOR UPDATE", doc_id):
        return None
    if not await conn.fetchval("""
        SELECT 1 FROM document_version WHERE doc_id=$1 AND version_id=$2 FOR UPDATE
    """, doc_id, version_id):
        return None
    version = await conn.fetchrow(ARCHIVE_CANDIDATES_SQL + " AND v.version_id=$4", doc_id, *retention_args(retention),
                                  version_id)
    if not version:
        return None
    rows = await conn.fetch(CHUNKS_SQL, version_id, doc_id)
    if not rows:
        return None
    return version["doc_version"], [dict(row) for row in rows]


async def archive_version(conn, s3, bucket, doc_id, version_id, *, timeout_s: float | None = None, retention=None):
    """`retention` 이 없으면 이 판 하나를 위해 읽음(틀린 값은 ValueError, archive_document 가 그 바퀴를 건너뜀)."""
    key = object_key(version_id)
    put_version = None
    io_timeout = ARCHIVE_IO_TIMEOUT_S if timeout_s is None else timeout_s
    retention = retention or await read_retention(conn)
    # The version row also serializes the PUT with the received offboarding function.
    async with conn.transaction():
        snapshot = await _locked_snapshot(conn, doc_id, version_id, retention)
        if snapshot is None:
            return
        doc_version, chunks = snapshot
        _validate_chunks(chunks, doc_id, doc_version)
        data = json.dumps({"version_id": str(version_id), "doc_id": doc_id, "doc_version": doc_version,
                           "chunks": chunks}, ensure_ascii=False, separators=(",", ":")).encode()
        digest = hashlib.sha256(data).hexdigest()
        try:
            async with asyncio.timeout(io_timeout):
                put = await asyncio.to_thread(s3.put_object, Bucket=bucket, Key=key, Body=data,
                                              ContentType="application/json", ChecksumSHA256=_checksum(digest),
                                              IfNoneMatch="*")
            put_version = put.get("VersionId")
            if not put_version or put_version == "null":
                raise ValueError("Archive PUT did not return a VersionId")
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                _put_unknown(version_id, key)
                raise
        except (Exception, asyncio.CancelledError):
            _put_unknown(version_id, key)
            raise

    async with asyncio.timeout(io_timeout):
        saved = await asyncio.to_thread(read_archive, s3, bucket, version_id, put_version, digest)
    async with conn.transaction():
        if await _locked_snapshot(conn, doc_id, version_id, retention) == snapshot:
            await conn.execute("""
                UPDATE document_version
                SET chunk_archive_uri=$2, chunk_archive_version_id=$3, chunk_archive_sha256=$4
                WHERE version_id=$1
            """, version_id, archive_uri(bucket, version_id), saved.object_version, saved.sha256)


def _put_unknown(version_id, key):
    log.warning("청크 보관 PUT 결과 확인 필요 %s", key,
                extra={"event": "archive.put_unknown", "raw_id": str(version_id), "code": "OPS:ARCHIVE_PUT_UNKNOWN"})


def _retention_invalid() -> None:
    log.warning("보관 기간 설정이 검증을 통과하지 못해 이번 청크 보관을 건너뜀(다음 바퀴에 다시)",
                extra={"event": "archive.retention_invalid", "key": "retention_policy", "code": "SETTING_INVALID"})


async def archive_document(conn, s3, bucket, doc_id, *, timeout_s: float | None = None, retention=None):
    """문서 하나의 보관 후보를 S3 에 고정. 게시 뒤 워커도 부름: 어떤 실패도 올리지 않고 False(게시는 이미 끝남).
    `retention` 이 없으면 여기서 읽음(작업마다)."""
    try:
        retention = retention or await read_retention(conn)
        candidates = await conn.fetch(ARCHIVE_CANDIDATES_SQL + " ORDER BY fn_parse_doc_version_key(v.doc_version) DESC",
                                      doc_id, *retention_args(retention))
    except ValidationError:
        _retention_invalid()
        return False
    except Exception as exc:
        log.warning("청크 보관 후보 조회 실패", extra={"event": "archive.json_failed", "code": type(exc).__name__})
        return False
    kwargs = {"timeout_s": timeout_s} if timeout_s is not None else {}
    kwargs["retention"] = retention
    for row in candidates:
        vid = row["version_id"]
        try:
            await archive_version(conn, s3, bucket, doc_id, vid, **kwargs)
        except Exception as exc:
            log.warning("청크 보관 실패", extra={"event": "archive.json_failed", "raw_id": str(vid), "code": type(exc).__name__})
            if connection_lost(conn) or conn.is_in_transaction():
                return False
    return True


async def reconcile_archives(pool, s3, bucket, *, timeout_s: float | None = None):
    async with pool.acquire() as conn, advisory_lock(conn, RECONCILE_LOCK, "chunk-archive") as owns_cycle:
        if not owns_cycle:
            return
        try:  # 한 바퀴에 한 번 읽어 이 바퀴의 문서 모두에 씀
            retention = await read_retention(conn)
        except ValidationError:
            _retention_invalid()
            return
        documents = await conn.fetch(f"""
            SELECT DISTINCT v.doc_id
            FROM document_version v
            JOIN document d ON d.doc_id=v.doc_id
            WHERE v.chunk_archive_uri IS NULL AND v.pii_purged_at IS NULL
              AND ({purgeable_archived_predicate(1)})
              AND EXISTS (SELECT 1 FROM chunk_history c WHERE c.version_id=v.version_id AND c.doc_id=v.doc_id)
            ORDER BY v.doc_id
        """, *retention_args(retention))
        kwargs = {"timeout_s": timeout_s} if timeout_s is not None else {}
        kwargs["retention"] = retention
        for doc in documents:
            if not await archive_document(conn, s3, bucket, doc["doc_id"], **kwargs):
                return


async def watch_archives(pool, s3, bucket, *, period_s: float | None = None, timeout_s: float | None = None):
    kwargs = {"timeout_s": timeout_s} if timeout_s is not None else {}
    while True:
        await asyncio.sleep(RECONCILE_PERIOD_S if period_s is None else period_s)
        try:
            await reconcile_archives(pool, s3, bucket, **kwargs)
        except Exception as exc:
            log.warning("청크 보관 대조 실패", extra={"event": "archive.json_failed", "code": type(exc).__name__})
