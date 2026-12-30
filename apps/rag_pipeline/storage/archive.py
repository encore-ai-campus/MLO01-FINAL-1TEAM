"""공간 2(이전 판 조각 보관본) S3 어댑터."""
import hashlib
from typing import Any
from uuid import UUID

from rag_pipeline.config import Config
from rag_pipeline.storage.address import archive_key, archive_uri, same_archive_uri
from rag_pipeline.storage.ports import StorageContentError, VersionRef
from rag_pipeline.storage import s3
from rag_pipeline.storage.s3 import (
    _checksum_b64,
    checksum_errors,
    is_unpinned,
    parse_s3_ref,
    put_new,
    require_bucket_versioning,
    s3_errors,
)


class S3ArchiveStore:
    """공간 2(이전 판 조각 보관본) S3 어댑터."""

    def __init__(self, client: Any, bucket: str, *, kms_key_id: str | None = None) -> None:
        self._client = client
        self.bucket = bucket
        self._encryption = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key_id} if kms_key_id else {}

    def close(self) -> None:
        self._client.close()

    def matches_uri(self, version_id: str | UUID, uri: str | None) -> bool:
        return same_archive_uri(uri, self.bucket, version_id)

    def check(self) -> None:
        require_bucket_versioning(
            self._client,
            self.bucket,
            lambda _status: "CHUNK_ARCHIVE_BUCKET must have versioning enabled",
        )

    def put_once(self, version_id: str | UUID, data: bytes, sha256: str) -> VersionRef | None:
        key = archive_key(version_id)
        put = put_new(self._client, data, sha256, Bucket=self.bucket, Key=key, ContentType="application/json", **self._encryption)
        if put is None:
            return None
        put_version = put.get("VersionId")
        if not put_version or put_version == "null":
            raise ValueError("Archive PUT did not return a VersionId")
        return VersionRef(archive_uri(self.bucket, version_id), put_version)

    def latest_ref(self, version_id: str | UUID) -> VersionRef:
        key = archive_key(version_id)
        with s3_errors():
            head = self._client.head_object(Bucket=self.bucket, Key=key)
        version = head.get("VersionId")
        if not version or version == "null":
            raise StorageContentError("Archive object identity or checksum differs", cause_name="ValueError")
        return VersionRef(archive_uri(self.bucket, version_id), version)

    def read_pinned(self, ref: VersionRef, expected_sha256: str) -> bytes:
        bucket, key = parse_s3_ref(ref, self.bucket, "Archive")
        with s3_errors(), checksum_errors("Archive checksum differs"):
            result = self._client.get_object(Bucket=bucket, Key=key, VersionId=ref.version_id, ChecksumMode="ENABLED")
            with result["Body"] as body:
                data = body.read()
        if not _is_intact_archive(result, ref.version_id, data, expected_sha256):
            raise StorageContentError("Archive object identity or checksum differs", cause_name="ValueError")
        return data


def _is_intact_archive(result: dict, version_id: str, data: bytes, expected_sha256: str) -> bool:
    version = result.get("VersionId")
    sha256 = hashlib.sha256(data).hexdigest()
    if is_unpinned(version) or version != version_id:
        return False
    if sha256 != expected_sha256 or len(data) != result["ContentLength"]:
        return False
    return _checksum_b64(sha256) == result.get("ChecksumSHA256")


def build_archive_store(cfg: Config) -> S3ArchiveStore | None:
    if not cfg.chunk_archive_bucket:
        return None
    return S3ArchiveStore(s3.make_s3_client(cfg, max_attempts=1), cfg.chunk_archive_bucket, kms_key_id=cfg.kms_key_id)
