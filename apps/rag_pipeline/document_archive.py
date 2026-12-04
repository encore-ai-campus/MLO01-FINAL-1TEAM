"""Immutable old-version chunk objects and the version-number retention rule."""
import asyncio
import base64
import hashlib
import json
import logging

from botocore.exceptions import ChecksumError, ClientError, FlexibleChecksumError

from rag_pipeline.reconcile import RECONCILE_PERIOD_S

log = logging.getLogger(__name__)
ARCHIVE_IO_TIMEOUT_S = 10
VERSIONS_SQL = """
SELECT version_id, doc_version, version_status, fn_parse_doc_version_key(doc_version) AS version_key,
       pii_purged_at, chunk_archive_uri, effective_to
FROM document_version WHERE doc_id=$1
ORDER BY version_key DESC, created_at DESC
"""
CHUNKS_SQL = """
SELECT chunk_id, chunk_index, section_path, content FROM chunk
WHERE version_id=$1 AND doc_id=$2 ORDER BY chunk_index, chunk_id
"""


def predecessor(current, versions):
    if current is None:
        return None
    return next((row for row in versions if row["version_status"] == "archived" and
                 row["version_key"] < current["version_key"]), None)


def archive_candidates(current_id, versions):
    current = next((row for row in versions if row["version_id"] == current_id), None)
    old = [row for row in versions if row["version_status"] == "archived"]
    if current_id is None:
        old = old[2:]
    elif current is None:
        return []  # 포인터가 다른 문서를 가리키는 경우는 확인 필요.
    else:
        previous = predecessor(current, versions)
        old = [row for row in old if row["version_id"] != current_id and row != previous]
    return [row["version_id"] for row in old if row["pii_purged_at"] is None and not row["chunk_archive_uri"]]


def object_key(version_id):
    return f"content/{version_id}.json"


def archive_uri(bucket, version_id):
    return f"s3://{bucket}/{object_key(version_id)}"


def _checksum(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def read_archive(s3, bucket, version_id, object_version=None):
    params = {"Bucket": bucket, "Key": object_key(version_id), "ChecksumMode": "ENABLED"}
    if object_version:
        params["VersionId"] = object_version
    result = s3.get_object(**params)
    try:
        with result["Body"] as body:
            data = body.read()
    except (ChecksumError, FlexibleChecksumError):
        raise ValueError("Archive checksum differs") from None
    if ((object_version and result.get("VersionId") != object_version)
            or len(data) != result["ContentLength"] or _checksum(data) != result.get("ChecksumSHA256")):
        raise ValueError("Archive object identity or checksum differs")
    return data


def archive_chunks(data, version_id, doc_id, doc_version):
    document = json.loads(data)
    if not isinstance(document, dict) or (
        document.get("version_id"), document.get("doc_id"), document.get("doc_version")
    ) != (str(version_id), doc_id, doc_version):
        raise ValueError("Archive version identity differs")
    chunks = document.get("chunks")
    if not isinstance(chunks, list) or not 0 < len(chunks) <= 999:
        raise ValueError("Invalid archive chunk count")
    for index, chunk in enumerate(chunks, start=1):
        if (not isinstance(chunk, dict) or type(chunk.get("chunk_index")) is not int
                or chunk["chunk_index"] != index or chunk.get("chunk_id") != f"{doc_id}::{doc_version}::c{index:03d}"
                or not all(isinstance(chunk.get(k), str) and "\0" not in chunk[k] for k in ("section_path", "content"))):
            raise ValueError("Archive chunk identity or content differs")
    return chunks


async def _locked_archive_data(conn, doc_id, version_id):
    doc = await conn.fetchrow("SELECT current_version_id FROM document WHERE doc_id=$1 FOR UPDATE", doc_id)
    if not doc:
        return None
    locked = await conn.fetchval("""
        SELECT 1 FROM document_version WHERE doc_id=$1 AND version_id=$2 FOR UPDATE
    """, doc_id, version_id)
    if not locked:
        return None
    versions = await conn.fetch(VERSIONS_SQL, doc_id)
    if version_id not in archive_candidates(doc["current_version_id"], versions):
        return None
    rows = await conn.fetch(CHUNKS_SQL, version_id, doc_id)
    if not rows:
        return None
    version = next(row for row in versions if row["version_id"] == version_id)
    data = json.dumps({"version_id": str(version_id), "doc_id": doc_id, "doc_version": version["doc_version"],
                       "chunks": [dict(row) for row in rows]}, ensure_ascii=False, separators=(",", ":")).encode()
    archive_chunks(data, version_id, doc_id, version["doc_version"])
    return data


async def archive_version(conn, s3, bucket, doc_id, version_id):
    # The version row also serializes the PUT with the received offboarding function.
    key = object_key(version_id)
    put_version = None
    async with conn.transaction():
        data = await _locked_archive_data(conn, doc_id, version_id)
        if data is None:
            return
        try:
            async with asyncio.timeout(ARCHIVE_IO_TIMEOUT_S):
                put = await asyncio.to_thread(s3.put_object, Bucket=bucket, Key=key, Body=data,
                                              ContentType="application/json", ChecksumSHA256=_checksum(data),
                                              IfNoneMatch="*")
            put_version = put.get("VersionId")
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                _put_unknown(version_id, key)
                raise
        except (Exception, asyncio.CancelledError):
            _put_unknown(version_id, key)
            raise

    async with asyncio.timeout(ARCHIVE_IO_TIMEOUT_S):
        saved = await asyncio.to_thread(read_archive, s3, bucket, version_id, put_version)
    if saved != data:
        raise ValueError("Stored object differs from the PostgreSQL chunks")
    async with conn.transaction():
        if await _locked_archive_data(conn, doc_id, version_id) == saved:
            await conn.execute("UPDATE document_version SET chunk_archive_uri=$2 WHERE version_id=$1",
                               version_id, archive_uri(bucket, version_id))


def _put_unknown(version_id, key):
    log.warning("청크 보관 PUT 결과 확인 필요 %s", key,
                extra={"event": "archive.put_unknown", "raw_id": str(version_id), "code": "OPS:ARCHIVE_PUT_UNKNOWN"})


async def archive_document(conn, s3, bucket, doc_id):
    vid = None
    try:
        doc = await conn.fetchrow("SELECT current_version_id FROM document WHERE doc_id=$1", doc_id)
        if doc:
            for vid in archive_candidates(doc["current_version_id"], await conn.fetch(VERSIONS_SQL, doc_id)):
                await archive_version(conn, s3, bucket, doc_id, vid)
    except Exception as exc:
        log.warning("청크 보관 실패", extra={"event": "archive.json_failed", "raw_id": str(vid) if vid else None,
                                          "code": type(exc).__name__})


async def watch_archives(pool, s3, bucket):
    while True:
        await asyncio.sleep(RECONCILE_PERIOD_S)
        try:
            async with pool.acquire() as conn:
                documents = await conn.fetch("""
                    SELECT DISTINCT v.doc_id FROM document_version v
                    WHERE v.version_status='archived' AND v.chunk_archive_uri IS NULL AND v.pii_purged_at IS NULL
                      AND EXISTS (SELECT 1 FROM chunk c WHERE c.version_id=v.version_id)
                    ORDER BY v.doc_id
                """)
                for doc in documents:
                    await archive_document(conn, s3, bucket, doc["doc_id"])
        except Exception as exc:
            log.warning("청크 보관 대조 실패", extra={"event": "archive.json_failed", "code": type(exc).__name__})
