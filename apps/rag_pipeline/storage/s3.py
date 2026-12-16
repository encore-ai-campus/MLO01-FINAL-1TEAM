"""S3 호환 저장소 어댑터(RustFS · AWS S3). 파이프라인 안에서 유일하게 boto3/botocore 를 import 한다."""
import base64
import hashlib
from collections.abc import Callable
from time import monotonic
from typing import Any
from uuid import UUID

import boto3
from botocore.config import Config as S3Config
from botocore.exceptions import BotoCoreError, ChecksumError, ClientError, FlexibleChecksumError

from rag_pipeline.config import Config
from rag_pipeline.storage.address import (
    archive_key,
    archive_uri,
    original_key,
    original_uri,
    parse_s3_uri,
    same_archive_uri,
)
from rag_pipeline.storage.ports import (
    StorageAccessError,
    StorageAddressError,
    StorageContentError,
    StorageError,
    StorageNotFoundError,
    StorageRequestError,
    StorageTransientError,
    UploadReservation,
    VersionRef,
)


def _checksum_b64(sha256: str) -> str:
    return base64.b64encode(bytes.fromhex(sha256)).decode()


def _translate_s3_error(exc: Exception, *, is_put: bool = False) -> StorageError:
    cause_name = type(exc).__name__
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        meta = exc.response.get("ResponseMetadata", {})
        status = meta.get("HTTPStatusCode", 0)
        # SDK 재시도 뒤 거절은 앞선 시도의 저장 여부를 증명할 수 없으므로 확실한 실패로 보지 않는다.
        definitive = (
            is_put
            and not meta.get("RetryAttempts")
            and 400 <= status < 500
            and status not in (408, 429)
            and code not in ("RequestTimeout", "RequestTimeoutException")
        )
        if code in ("NoSuchKey", "NoSuchVersion", "404"):
            return StorageNotFoundError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
        if code in ("AccessDenied", "403", "InvalidAccessKeyId", "SignatureDoesNotMatch") or status == 403:
            return StorageAccessError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
        if status >= 500 or not status:
            return StorageTransientError(str(exc), definitive_put_failure=False, cause_name=cause_name)
        return StorageRequestError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
    return StorageTransientError(str(exc), definitive_put_failure=False, cause_name=cause_name)


def _require_bucket_versioning(client: Any, bucket: str, message_for: Callable[[Any], str]) -> None:
    try:
        config = client.get_bucket_versioning(Bucket=bucket)
    except (ClientError, BotoCoreError) as exc:
        raise _translate_s3_error(exc) from None
    status = config.get("Status")
    if status != "Enabled":
        raise RuntimeError(message_for(status))


def _file_matches(body, size: int, sha256: str | None, deadline: float | None) -> bool:
    if sha256 is None:
        return False
    digest = hashlib.sha256()
    seen = 0
    while seen <= size:
        if deadline is not None and monotonic() >= deadline:
            raise TimeoutError("Reservation comparison timed out")
        data = body.read(min(64 * 1024, size + 1 - seen))
        if not data:
            return seen == size and digest.hexdigest() == sha256
        digest.update(data)
        seen += len(data)
    return False


class S3OriginalStore:
    """공간 1(원본 문서) S3 어댑터."""

    def __init__(self, client: Any, bucket: str, *, kms_key_id: str | None = None) -> None:
        self._client = client
        self.bucket = bucket
        self.kms_key_id = kms_key_id

    def close(self) -> None:
        self._client.close()

    def check(self) -> None:
        _require_bucket_versioning(
            self._client,
            self.bucket,
            lambda status: f"원천 버킷 {self.bucket} 의 버전 관리가 켜져 있지 않습니다(Status={status})",
        )

    def put_version(self, doc_id: str, reservation: UploadReservation, data: bytes, sha256: str) -> VersionRef:
        key = original_key(doc_id)
        kw: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": data,
            "ContentType": "text/markdown; charset=utf-8",
            "ChecksumSHA256": _checksum_b64(sha256),
            "Metadata": {"intake_id": reservation.intake_id, "uploaded_by": reservation.uploaded_by},
        }
        if self.kms_key_id:
            kw |= {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.kms_key_id}
        try:
            res = self._client.put_object(**kw)
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc, is_put=True) from None
        version_id = res.get("VersionId")
        if not version_id or version_id == "null":
            raise RuntimeError("원천 버킷이 판 ID 를 돌려주지 않았습니다(버전 관리 확인)")
        return VersionRef(original_uri(self.bucket, doc_id), version_id)

    def read_version(self, ref: VersionRef, expected_sha256: str) -> bytes:
        try:
            bucket, key = parse_s3_uri(ref.uri)
        except ValueError as exc:
            raise StorageAddressError(str(exc), cause_name="ValueError") from None
        if bucket != self.bucket or not ref.version_id or ref.version_id == "null":
            raise StorageAddressError("Original URI bucket or version differs", cause_name="ValueError")
        try:
            res = self._client.get_object(Bucket=bucket, Key=key, VersionId=ref.version_id)
            with res["Body"] as body:
                data = body.read()
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise StorageContentError("Original checksum differs", cause_name="ValueError")
        return data

    def versions(self, doc_id: str) -> list[str]:
        """그 문서 키의 판 ID 를 새것부터 끝 쪽까지 돌려준다(같은 초는 S3 목록 순서 유지)."""
        key = original_key(doc_id)
        try:
            pages = self._client.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=key)
            items = [v for page in pages for v in page.get("Versions", []) if v["Key"] == key]
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        return [v["VersionId"] for v in sorted(items, key=lambda v: v["LastModified"], reverse=True)]

    def find_reserved(
        self,
        doc_id: str,
        reservation: UploadReservation,
        *,
        deadline: float | None = None,
    ) -> VersionRef | None:
        """정확한 키의 모든 판 목록을 끝까지 확인한 뒤 가장 새 완전 일치 판을 돌려준다."""
        key = original_key(doc_id)
        newest: str | None = None
        ambiguous = False
        size, sha256 = reservation.size, reservation.sha256
        try:
            pages = self._client.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=key)
            for page in pages:
                for item in page.get("Versions", ()):
                    if deadline is not None and monotonic() >= deadline:
                        raise TimeoutError("Reservation comparison timed out")
                    if item["Key"] != key:
                        continue
                    version = item["VersionId"]
                    if not version or version == "null":
                        raise StorageContentError("Unverifiable object version", cause_name="ValueError")
                    request = {"Bucket": self.bucket, "Key": key, "VersionId": version}
                    head = self._client.head_object(**request)
                    if head.get("VersionId") != version:
                        raise StorageContentError("S3 returned a different version", cause_name="ValueError")
                    metadata = head.get("Metadata", {})
                    if metadata.get("intake_id") != reservation.intake_id:
                        continue
                    if metadata.get("uploaded_by") != reservation.uploaded_by or size is None or head["ContentLength"] != size:
                        ambiguous = True
                        continue
                    obj = self._client.get_object(**request)
                    with obj["Body"] as body:
                        if (
                            obj.get("VersionId") != version
                            or obj.get("Metadata") != metadata
                            or obj["ContentLength"] != size
                            or not _file_matches(body, size, sha256, deadline)
                        ):
                            ambiguous = True
                            continue
                    if newest is None:
                        newest = version
                if deadline is not None and monotonic() >= deadline:
                    raise TimeoutError("Reservation comparison timed out")
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        if ambiguous:
            raise StorageContentError("Reserved object identity, size or checksum differs", cause_name="ValueError")
        return VersionRef(original_uri(self.bucket, doc_id), newest) if newest is not None else None


class S3ArchiveStore:
    """공간 2(이전 판 조각 보관본) S3 어댑터."""

    def __init__(self, client: Any, bucket: str) -> None:
        self._client = client
        self.bucket = bucket

    def close(self) -> None:
        self._client.close()

    def matches_uri(self, version_id: str | UUID, uri: str | None) -> bool:
        return same_archive_uri(uri, self.bucket, version_id)

    def check(self) -> None:
        _require_bucket_versioning(
            self._client,
            self.bucket,
            lambda _status: "CHUNK_ARCHIVE_BUCKET must have versioning enabled",
        )

    def _read_object(
        self,
        bucket: str,
        key: str,
        *,
        expected_version: str | None,
        expected_sha256: str,
    ) -> tuple[bytes, str]:
        params: dict[str, Any] = {"Bucket": bucket, "Key": key, "ChecksumMode": "ENABLED"}
        if expected_version:
            params["VersionId"] = expected_version
        try:
            result = self._client.get_object(**params)
            with result["Body"] as body:
                data = body.read()
        except (ChecksumError, FlexibleChecksumError):
            raise StorageContentError("Archive checksum differs", cause_name="ValueError") from None
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        version = result.get("VersionId")
        sha256 = hashlib.sha256(data).hexdigest()
        if (
            not version
            or version == "null"
            or (expected_version and version != expected_version)
            or sha256 != expected_sha256
            or len(data) != result["ContentLength"]
            or _checksum_b64(sha256) != result.get("ChecksumSHA256")
        ):
            raise StorageContentError("Archive object identity or checksum differs", cause_name="ValueError")
        return data, version

    def put_once(self, version_id: str | UUID, data: bytes, sha256: str) -> VersionRef | None:
        key = archive_key(version_id)
        uri = archive_uri(self.bucket, version_id)
        try:
            put = self._client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType="application/json",
                ChecksumSHA256=_checksum_b64(sha256),
                IfNoneMatch="*",
            )
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
                return None
            raise _translate_s3_error(exc, is_put=True) from None
        except BotoCoreError as exc:
            raise _translate_s3_error(exc, is_put=True) from None
        put_version = put.get("VersionId")
        if not put_version or put_version == "null":
            raise ValueError("Archive PUT did not return a VersionId")
        return VersionRef(uri, put_version)

    def latest_ref(self, version_id: str | UUID) -> VersionRef:
        key = archive_key(version_id)
        try:
            head = self._client.head_object(Bucket=self.bucket, Key=key)
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        version = head.get("VersionId")
        if not version or version == "null":
            raise StorageContentError("Archive object identity or checksum differs", cause_name="ValueError")
        return VersionRef(archive_uri(self.bucket, version_id), version)

    def read_pinned(self, ref: VersionRef, expected_sha256: str) -> bytes:
        try:
            bucket, key = parse_s3_uri(ref.uri)
        except ValueError as exc:
            raise StorageAddressError(str(exc), cause_name="ValueError") from None
        if bucket != self.bucket or not ref.version_id or ref.version_id == "null":
            raise StorageAddressError("Archive URI bucket or version differs", cause_name="ValueError")
        data, _ = self._read_object(
            bucket,
            key,
            expected_version=ref.version_id,
            expected_sha256=expected_sha256,
        )
        return data


def _make_s3_client(cfg: Config, *, max_attempts: int | None = None):
    kwargs: dict[str, Any] = {
        "connect_timeout": cfg.s3_connect_timeout_s,
        "read_timeout": cfg.s3_read_timeout_s,
    }
    if max_attempts is not None:
        kwargs["retries"] = {"total_max_attempts": max_attempts}
    return boto3.client("s3", endpoint_url=cfg.s3_endpoint_url, config=S3Config(**kwargs))


def build_original_store(cfg: Config, *, max_attempts: int | None = None) -> S3OriginalStore:
    return S3OriginalStore(
        _make_s3_client(cfg, max_attempts=max_attempts),
        cfg.raw_bucket,
        kms_key_id=cfg.kms_key_id,
    )


def build_archive_store(cfg: Config) -> S3ArchiveStore | None:
    if not cfg.chunk_archive_bucket:
        return None
    return S3ArchiveStore(_make_s3_client(cfg, max_attempts=1), cfg.chunk_archive_bucket)
