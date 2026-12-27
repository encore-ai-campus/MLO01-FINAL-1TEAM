"""S3 호환 저장소 어댑터(RustFS · AWS S3). 파이프라인 안에서 유일하게 boto3/botocore 를 import 한다."""
import base64
import hashlib
from collections.abc import Callable, Iterator, Sequence
from time import monotonic
from typing import Any
from uuid import UUID

import boto3
from botocore.config import Config as S3Config
from botocore.exceptions import BotoCoreError, ChecksumError, ClientError, FlexibleChecksumError

from rag_pipeline.config import S3_ATTEMPTS, Config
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

DELETE_AT_ONCE = 1000  # S3 가 한 번에 받는 수


def _checksum_b64(sha256: str) -> str:
    return base64.b64encode(bytes.fromhex(sha256)).decode()


def _put_surely_rejected(meta: dict, status: int, code: str) -> bool:
    # SDK 재시도 뒤 거절은 앞선 시도의 저장 여부를 증명할 수 없으므로 확실한 실패로 보지 않는다.
    if meta.get("RetryAttempts") or not 400 <= status < 500:
        return False
    return status not in (408, 429) and code not in ("RequestTimeout", "RequestTimeoutException")


def _translate_s3_error(exc: Exception, *, is_put: bool = False) -> StorageError:
    cause_name = type(exc).__name__
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        meta = exc.response.get("ResponseMetadata", {})
        status = meta.get("HTTPStatusCode", 0)
        definitive = is_put and _put_surely_rejected(meta, status, code)
        if code in ("NoSuchKey", "NoSuchVersion", "404"):
            return StorageNotFoundError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
        if code in ("AccessDenied", "403", "InvalidAccessKeyId", "SignatureDoesNotMatch") or status == 403:
            return StorageAccessError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
        if status >= 500 or not status:
            return StorageTransientError(str(exc), definitive_put_failure=False, cause_name=cause_name)
        return StorageRequestError(str(exc), definitive_put_failure=definitive, cause_name=cause_name)
    return StorageTransientError(str(exc), definitive_put_failure=False, cause_name=cause_name)


def put_new(client: Any, data: bytes, sha256: str, **kw: Any) -> dict | None:
    """같은 이름의 객체가 없을 때만 씀. 이미 있으면 None."""
    try:
        return client.put_object(**kw, Body=data, ChecksumSHA256=_checksum_b64(sha256), IfNoneMatch="*")
    except (ClientError, BotoCoreError) as exc:
        if isinstance(exc, ClientError) and exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
            return None
        raise _translate_s3_error(exc, is_put=True) from None


def read_object(client: Any, **kw: Any) -> bytes:
    try:
        with client.get_object(**kw)["Body"] as body:
            return body.read()
    except (ClientError, BotoCoreError) as exc:
        raise _translate_s3_error(exc) from None


def object_versions(client: Any, **kw: Any) -> Iterator[tuple[str, str]]:
    """(이름, 판). 판을 남기지 않는 버킷이면 판은 `null`, 지운 표시도 판 하나로 나옴."""
    try:
        for page in client.get_paginator("list_object_versions").paginate(**kw):
            yield from ((item["Key"], item["VersionId"]) for kind in ("Versions", "DeleteMarkers") for item in page.get(kind, ()))
    except (ClientError, BotoCoreError) as exc:
        raise _translate_s3_error(exc) from None


def delete_versions(client: Any, bucket: str, versions: Sequence[tuple[str, str]]) -> None:
    """판까지 지움(버킷이 지난 판을 남겨 두어도 남지 않게). 하나라도 못 지우면 오류."""
    for start in range(0, len(versions), DELETE_AT_ONCE):
        objects = [{"Key": key, "VersionId": version} for key, version in versions[start:start + DELETE_AT_ONCE]]
        try:
            result = client.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        if errors := result.get("Errors"):
            raise StorageAccessError(f"{len(errors)} objects were not deleted", cause_name=errors[0].get("Code"))


def _parse_s3_ref(ref: VersionRef, expected_bucket: str, label: str) -> tuple[str, str]:
    try:
        bucket, key = parse_s3_uri(ref.uri)
    except ValueError as exc:
        raise StorageAddressError(str(exc), cause_name="ValueError") from None
    if bucket != expected_bucket or _is_unpinned(ref.version_id):
        raise StorageAddressError(f"{label} URI bucket or version differs", cause_name="ValueError")
    return bucket, key


def _is_unpinned(version: str | None) -> bool:
    return not version or version == "null"


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and monotonic() >= deadline:
        raise TimeoutError("Reservation comparison timed out")


def _matching_versions(items, key: str, deadline: float | None):
    for item in items:
        _check_deadline(deadline)
        if item["Key"] == key:
            yield item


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
        _check_deadline(deadline)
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
            "ContentType": reservation.media_type,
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
        bucket, key = _parse_s3_ref(ref, self.bucket, "Original")
        data = read_object(self._client, Bucket=bucket, Key=key, VersionId=ref.version_id)
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise StorageContentError("Original checksum differs", cause_name="ValueError")
        return data

    def has_version(self, doc_id: str, version_id: str) -> bool:
        """지정한 원본 판 ID 가 저장소에 실존하는지 판 고정 HEAD 로 확인한다."""
        if not version_id or version_id == "null":
            return False
        try:
            head = self._client.head_object(Bucket=self.bucket, Key=original_key(doc_id), VersionId=version_id)
        except (ClientError, BotoCoreError) as exc:
            err = _translate_s3_error(exc)
            if isinstance(err, StorageNotFoundError):
                return False
            raise err from None
        return head.get("VersionId") == version_id

    def _iter_key_versions(self, key: str, *, deadline: float | None = None):
        pages = self._client.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=key)
        for page in pages:
            yield from _matching_versions(page.get("Versions", ()), key, deadline)
            _check_deadline(deadline)

    def versions(self, doc_id: str) -> list[str]:
        """그 문서 키의 판 ID 를 새것부터 끝 쪽까지 돌려준다(같은 초는 S3 목록 순서 유지)."""
        key = original_key(doc_id)
        try:
            items = list(self._iter_key_versions(key))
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
        try:
            newest, ambiguous = self._scan_reserved(key, reservation, deadline)
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        if ambiguous:
            raise StorageContentError("Reserved object identity, size or checksum differs", cause_name="ValueError")
        return VersionRef(original_uri(self.bucket, doc_id), newest) if newest is not None else None

    def _scan_reserved(self, key: str, reservation: UploadReservation, deadline: float | None) -> tuple[str | None, bool]:
        """(가장 새 완전 일치 판, 같은 접수인데 다른 판이 있었는지). 목록은 끝까지 읽는다."""
        newest: str | None = None
        ambiguous = False
        for item in self._iter_key_versions(key, deadline=deadline):
            version = item["VersionId"]
            if _is_unpinned(version):
                raise StorageContentError("Unverifiable object version", cause_name="ValueError")
            same = self._compare_reserved(key, version, reservation, deadline)
            if same is None:
                continue
            if not same:
                ambiguous = True
            elif newest is None:
                newest = version
        return newest, ambiguous

    def _compare_reserved(self, key: str, version: str, reservation: UploadReservation,
                          deadline: float | None) -> bool | None:
        """None: 다른 접수의 판. False: 같은 접수인데 올린 이 · 크기 · 본문이 다름. True: 완전 일치."""
        request = {"Bucket": self.bucket, "Key": key, "VersionId": version}
        head = self._client.head_object(**request)
        if head.get("VersionId") != version:
            raise StorageContentError("S3 returned a different version", cause_name="ValueError")
        metadata = head.get("Metadata", {})
        if metadata.get("intake_id") != reservation.intake_id:
            return None
        if metadata.get("uploaded_by") != reservation.uploaded_by:
            return False
        if reservation.size is None or head["ContentLength"] != reservation.size:
            return False
        obj = self._client.get_object(**request)
        with obj["Body"] as body:
            if obj.get("VersionId") != version or obj.get("Metadata") != metadata:
                return False
            if obj["ContentLength"] != reservation.size:
                return False
            return _file_matches(body, reservation.size, reservation.sha256, deadline)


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
        _require_bucket_versioning(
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
        try:
            head = self._client.head_object(Bucket=self.bucket, Key=key)
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        version = head.get("VersionId")
        if not version or version == "null":
            raise StorageContentError("Archive object identity or checksum differs", cause_name="ValueError")
        return VersionRef(archive_uri(self.bucket, version_id), version)

    def read_pinned(self, ref: VersionRef, expected_sha256: str) -> bytes:
        bucket, key = _parse_s3_ref(ref, self.bucket, "Archive")
        try:
            result = self._client.get_object(Bucket=bucket, Key=key, VersionId=ref.version_id, ChecksumMode="ENABLED")
            with result["Body"] as body:
                data = body.read()
        except (ChecksumError, FlexibleChecksumError):
            raise StorageContentError("Archive checksum differs", cause_name="ValueError") from None
        except (ClientError, BotoCoreError) as exc:
            raise _translate_s3_error(exc) from None
        if not _is_intact_archive(result, ref.version_id, data, expected_sha256):
            raise StorageContentError("Archive object identity or checksum differs", cause_name="ValueError")
        return data


def _is_intact_archive(result: dict, version_id: str, data: bytes, expected_sha256: str) -> bool:
    version = result.get("VersionId")
    sha256 = hashlib.sha256(data).hexdigest()
    if _is_unpinned(version) or version != version_id:
        return False
    if sha256 != expected_sha256 or len(data) != result["ContentLength"]:
        return False
    return _checksum_b64(sha256) == result.get("ChecksumSHA256")


def make_s3_client(cfg: Config, *, max_attempts: int = S3_ATTEMPTS):
    return boto3.client("s3", endpoint_url=cfg.s3_endpoint_url, config=S3Config(
        connect_timeout=cfg.s3_connect_timeout_s, read_timeout=cfg.s3_read_timeout_s,
        retries={"mode": "legacy", "total_max_attempts": max_attempts}))


def build_original_store(cfg: Config, *, max_attempts: int = S3_ATTEMPTS) -> S3OriginalStore:
    return S3OriginalStore(make_s3_client(cfg, max_attempts=max_attempts), cfg.raw_bucket, kms_key_id=cfg.kms_key_id)


def build_archive_store(cfg: Config) -> S3ArchiveStore | None:
    if not cfg.chunk_archive_bucket:
        return None
    return S3ArchiveStore(make_s3_client(cfg, max_attempts=1), cfg.chunk_archive_bucket, kms_key_id=cfg.kms_key_id)
