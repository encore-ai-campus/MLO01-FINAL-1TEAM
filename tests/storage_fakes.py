"""저장소 포트(`OriginalStore` · `ArchiveStore` · `LawRawStore`)의 메모리 가짜 구현. 단위 · 통합 시험 공용."""
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Any
from uuid import UUID

from rag_pipeline.storage import (
    StorageAddressError,
    StorageContentError,
    StorageNotFoundError,
    UploadReservation,
    VersionRef,
    archive_key,
    archive_uri,
    original_key,
    original_uri,
    parse_s3_uri,
    same_archive_uri,
)


def _parse_ref(ref: VersionRef, expected_bucket: str, label: str) -> str:
    try:
        bucket, key = parse_s3_uri(ref.uri)
    except ValueError as exc:
        raise StorageAddressError(str(exc)) from None
    if bucket != expected_bucket or not ref.version_id or ref.version_id == "null":
        raise StorageAddressError(f"{label} URI bucket or version differs")
    return key


@dataclass
class _StoredOriginal:
    version_id: str
    data: bytes
    sha256: str
    reservation: UploadReservation
    modified_at: datetime
    listed: bool = True


class MemoryOriginalStore:
    """`OriginalStore` 포트의 메모리 가짜.

    `fail` 사전에 `"put" | "read" | "has_version" | "versions" | "find_reserved" | "check"` 키로 예외를 넣어 오류 경로를 시험한다.
    """

    def __init__(self, bucket: str = "raw", *, versioning_enabled: bool = True) -> None:
        self.bucket = bucket
        self.versioning_enabled = versioning_enabled
        self.closed = False
        self.fail: dict[str, Exception] = {}
        self.stored: list[dict[str, Any]] = []
        self._versions: dict[str, list[_StoredOriginal]] = {}
        self._clock = datetime(2026, 12, 2, tzinfo=timezone.utc)

    def close(self) -> None:
        self.closed = True

    def check(self) -> None:
        if exc := self.fail.get("check"):
            raise exc
        if not self.versioning_enabled:
            raise RuntimeError(f"원천 버킷 {self.bucket} 의 버전 관리가 켜져 있지 않습니다(Status=None)")

    def put(
        self,
        doc_id: str,
        data: bytes,
        *,
        intake_id: str = "",
        uploaded_by: str = "",
        version_id: str | None = None,
        modified_at: datetime | None = None,
    ) -> VersionRef:
        sha = hashlib.sha256(data).hexdigest()
        reservation = UploadReservation(intake_id=intake_id, uploaded_by=uploaded_by, size=len(data), sha256=sha)
        if modified_at is None:
            self._clock += timedelta(seconds=1)
            ts = self._clock
        else:
            ts = modified_at
        vid = version_id or uuid.uuid4().hex
        uri = original_uri(self.bucket, doc_id)
        self._versions.setdefault(doc_id, []).append(_StoredOriginal(vid, data, sha, reservation, ts))
        self.stored.append({
            "doc_id": doc_id,
            "key": original_key(doc_id),
            "uri": uri,
            "version_id": vid,
            "data": data,
            "sha256": sha,
            "reservation": reservation,
        })
        return VersionRef(uri, vid)

    def put_version(self, doc_id: str, reservation: UploadReservation, data: bytes, sha256: str) -> VersionRef:
        if exc := self.fail.get("put"):
            raise exc
        if hashlib.sha256(data).hexdigest() != sha256:
            raise StorageContentError("Original checksum differs")
        ref = self.put(doc_id, data, intake_id=reservation.intake_id, uploaded_by=reservation.uploaded_by)
        self.stored[-1]["reservation"] = reservation  # 받은 그대로(파일 종류)
        return ref

    def read_version(self, ref: VersionRef, expected_sha256: str) -> bytes:
        if exc := self.fail.get("read"):
            raise exc
        key = _parse_ref(ref, self.bucket, "Original")
        doc_id = key.removesuffix(".md") if key.endswith(".md") else key
        for entry in self._versions.get(doc_id, ()):
            if entry.version_id == ref.version_id:
                if hashlib.sha256(entry.data).hexdigest() != expected_sha256:
                    raise StorageContentError("Original checksum differs")
                return entry.data
        raise StorageNotFoundError(f"Missing version {ref.version_id}")

    def has_version(self, doc_id: str, version_id: str) -> bool:
        if exc := self.fail.get("has_version"):
            if isinstance(exc, StorageNotFoundError):
                return False
            raise exc
        if not version_id or version_id == "null":
            return False
        return any(entry.version_id == version_id for entry in self._versions.get(doc_id, ()))

    def versions(self, doc_id: str) -> list[str]:
        if exc := self.fail.get("versions"):
            raise exc
        listed = [e for e in reversed(self._versions.get(doc_id, ())) if e.listed]
        return [e.version_id for e in sorted(listed, key=lambda e: e.modified_at, reverse=True)]

    def find_reserved(
        self,
        doc_id: str,
        reservation: UploadReservation,
        *,
        deadline: float | None = None,
    ) -> VersionRef | None:
        if exc := self.fail.get("find_reserved"):
            raise exc
        newest: str | None = None
        ambiguous = False
        for entry in reversed(self._versions.get(doc_id, ())):
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError("Reservation comparison timed out")
            if not entry.listed:
                continue
            if entry.reservation.intake_id != reservation.intake_id:
                continue
            if (
                entry.reservation.uploaded_by != reservation.uploaded_by
                or reservation.size is None
                or len(entry.data) != reservation.size
                or hashlib.sha256(entry.data).hexdigest() != reservation.sha256
            ):
                ambiguous = True
                continue
            if newest is None:
                newest = entry.version_id
        if ambiguous:
            raise StorageContentError("Reserved object identity, size or checksum differs")
        return VersionRef(original_uri(self.bucket, doc_id), newest) if newest is not None else None

    def hide_from_listing(self, doc_id: str, version_id: str) -> None:
        for entry in self._versions.get(doc_id, ()):
            if entry.version_id == version_id:
                entry.listed = False

    def remove_version(self, doc_id: str, version_id: str) -> None:
        if doc_id in self._versions:
            self._versions[doc_id] = [e for e in self._versions[doc_id] if e.version_id != version_id]

    def clear_versions(self, doc_id: str) -> None:
        self._versions.pop(doc_id, None)

    def raw_bytes(self, doc_id: str, index: int = 0) -> bytes:
        return self._versions[doc_id][index].data


class MemoryArchiveStore:
    """`ArchiveStore` 포트의 메모리 가짜."""

    def __init__(self, bucket: str = "archive", *, versioning_enabled: bool = True) -> None:
        self.bucket = bucket
        self.versioning_enabled = versioning_enabled
        self.closed = False
        self.fail: dict[str, Exception] = {}
        self._objects: dict[tuple[str, str], bytes] = {}
        self._latest: dict[str, str] = {}

    def close(self) -> None:
        self.closed = True

    def matches_uri(self, version_id: str | UUID, uri: str | None) -> bool:
        return same_archive_uri(uri, self.bucket, version_id)

    def check(self) -> None:
        if exc := self.fail.get("check"):
            raise exc
        if not self.versioning_enabled:
            raise RuntimeError("CHUNK_ARCHIVE_BUCKET must have versioning enabled")

    def put_once(self, version_id: str | UUID, data: bytes, sha256: str) -> VersionRef | None:
        if exc := self.fail.get("put"):
            raise exc
        if hashlib.sha256(data).hexdigest() != sha256:
            raise StorageContentError("Archive checksum differs")
        key = archive_key(version_id)
        uri = archive_uri(self.bucket, version_id)
        if key in self._latest:
            return None
        vid = uuid.uuid4().hex
        self._objects[(key, vid)] = data
        self._latest[key] = vid
        return VersionRef(uri, vid)

    def latest_ref(self, version_id: str | UUID) -> VersionRef:
        if exc := self.fail.get("latest_ref"):
            raise exc
        key = archive_key(version_id)
        existing_ver = self._latest.get(key)
        if not existing_ver:
            raise StorageNotFoundError(f"Missing archive key {key}")
        return VersionRef(archive_uri(self.bucket, version_id), existing_ver)

    def read_pinned(self, ref: VersionRef, expected_sha256: str) -> bytes:
        if exc := self.fail.get("read"):
            raise exc
        key = _parse_ref(ref, self.bucket, "Archive")
        data = self._objects.get((key, ref.version_id))
        if data is None:
            raise StorageNotFoundError(f"Missing archive version {ref.version_id}")
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise StorageContentError("Archive object identity or checksum differs")
        return data


class MemoryLawRawStore:
    """`LawRawStore` 포트의 메모리 가짜."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_once(self, key: str, data: bytes) -> str | None:
        return f"s3://law/{key}" if self.objects.setdefault(key, data) == data else None

    def close(self) -> None: ...
