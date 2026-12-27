"""메모리 저장소(`Storage` 구현 하나)와, 실제 공간의 규칙(`OriginalStore` · `ArchiveStore` · `LawRawStore`)을 그 위에 얹은 시험용. 단위 · 통합 시험 공용."""
import hashlib
import io
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from rag_pipeline.storage import (
    ArchiveStore,
    LawRawStore,
    OriginalStore,
    Storage,
    StorageAccessError,
    StorageNotFoundError,
    StorageRequestError,
    StoredVersion,
    UploadReservation,
    VersionRef,
    original_key,
)
from rag_pipeline.storage.ports import OpenedVersion


@dataclass
class _Held:
    stored: StoredVersion
    data: bytes
    listed: bool = True


class MemoryStorage(Storage):
    """`fail` 에 `"put" | "open" | "find" | "list" | "check"` 로 예외를 넣어 오류 경로를 시험한다."""

    def __init__(self, url: str = "s3://memory", *, versions: bool = True, lock: bool = True) -> None:
        self.url, self.features = url, {"create_once", "checksum", *(("versions", "pins") if versions else ()), *(("lock",) if lock else ())}
        self.held: dict[str, list[_Held]] = {}  # 오래된 것부터
        self.fail: dict[str, Exception] = {}
        self.closed = False
        self._clock = datetime(2026, 12, 2, tzinfo=timezone.utc)
        self._one = Lock()

    def _raise(self, name: str) -> None:
        if exc := self.fail.get(name):
            raise exc

    def supports(self, feature) -> bool:
        self._raise("check")
        return feature in self.features

    def check(self) -> None:
        self._raise("check")

    def close(self) -> None:
        self.closed = True

    def put(self, key, body, sha256, *, media_type, tag=None, notes=None, create_once=False, lock_until=None, keep=None):
        self._raise("put")
        data = body.read_bytes() if isinstance(body, Path) else body
        if hashlib.sha256(data).hexdigest() != sha256:
            raise StorageRequestError("Body checksum differs", definitive_put_failure=True)
        if lock_until and "lock" not in self.features:
            raise StorageRequestError("No lock here", definitive_put_failure=True)
        with self._one:
            if create_once and self.held.get(key):
                return None
            if keep:
                if not any(h.stored.version_id == keep.version_id for h in self.held.get(key, ())):
                    stored = StoredVersion(key, keep.version_id, len(data), keep.modified, tag, dict(notes or {}), sha256, media_type=media_type)
                    self.held.setdefault(key, []).append(_Held(stored, data))
                    self.held[key].sort(key=lambda h: h.stored.modified)
                return keep.version_id
            self._clock += timedelta(seconds=1)
            version_id = uuid.uuid4().hex if "versions" in self.features else "null"
            stored = StoredVersion(key, version_id, len(data), self._clock, tag, dict(notes or {}), sha256, lock_until, media_type)
            kept = self.held.setdefault(key, []) if "versions" in self.features else self.held.__setitem__(key, []) or self.held[key]
            kept.append(_Held(stored, data))
        return version_id

    def _one_held(self, key, version_id) -> _Held:
        for held in reversed(self.held.get(key, ())):
            if version_id in (None, held.stored.version_id):
                return held
        raise StorageNotFoundError(f"Missing {key} {version_id}")

    @contextmanager
    def open(self, key, version_id=None):
        self._raise("open")
        held = self._one_held(key, version_id)
        yield OpenedVersion(held.stored, io.BytesIO(held.data).read)

    def find(self, key, version_id=None):
        try:
            self._raise("find")
            return self._one_held(key, version_id).stored
        except StorageNotFoundError:
            return None

    def versions(self, key):
        self._raise("list")
        yield from [h.stored for h in reversed(self.held.get(key, ())) if h.listed]

    def scan(self, folder="", *, with_leftovers=False):
        for key in sorted(self.held):
            if key.startswith(folder):
                yield from self.versions(key)

    def delete(self, versions):
        for version in versions:
            left = [h for h in self.held.get(version.key, ()) if h.stored.version_id != version.version_id]
            if version.locked_until and version.locked_until > datetime.now(timezone.utc):
                raise StorageAccessError("locked")
            self.held[version.key] = left
            if not left:
                del self.held[version.key]


def prepare_folder(root: Path, space: str) -> Path:
    """설치하는 사람이 하는 일(apps/rag_pipeline/storage/README.md)."""
    (root / ".staging").mkdir(parents=True)
    (root / ".rag-store").write_text(f"{space}\n시험 설치\n", encoding="utf-8")
    return root


class _InMemory:
    """공간의 규칙은 실제 것이고 저장소만 메모리."""

    storage: MemoryStorage

    @property
    def fail(self) -> dict[str, Exception]:
        return self.storage.fail

    @property
    def closed(self) -> bool:
        return self.storage.closed


class MemoryOriginalStore(_InMemory, OriginalStore):
    def __init__(self, bucket: str = "raw", *, versioning_enabled: bool = True) -> None:
        super().__init__(MemoryStorage(f"s3://{bucket}", versions=versioning_enabled))
        self.bucket = bucket
        self.stored: list[dict[str, Any]] = []  # 받은 차례대로

    def put(self, doc_id: str, data: bytes, *, intake_id: str = "", uploaded_by: str = "") -> VersionRef:
        sha256 = hashlib.sha256(data).hexdigest()
        return self.put_version(doc_id, UploadReservation(intake_id, uploaded_by, len(data), sha256), data, sha256)

    def put_version(self, doc_id: str, reservation: UploadReservation, data: bytes, sha256: str) -> VersionRef:
        ref = super().put_version(doc_id, reservation, data, sha256)
        self.stored.append({"doc_id": doc_id, "key": original_key(doc_id), "uri": ref.uri, "version_id": ref.version_id,
                            "data": data, "sha256": sha256, "reservation": reservation})
        return ref

    def _held(self, doc_id: str, version_id: str) -> _Held:
        return next(h for h in self.storage.held[original_key(doc_id)] if h.stored.version_id == version_id)

    def hide_from_listing(self, doc_id: str, version_id: str) -> None:
        self._held(doc_id, version_id).listed = False

    def set_modified(self, doc_id: str, version_id: str, at: datetime) -> None:
        held = self._held(doc_id, version_id)
        held.stored = replace(held.stored, modified=at)

    def remove_version(self, doc_id: str, version_id: str) -> None:
        self.storage.delete([self._held(doc_id, version_id).stored])

    def clear_versions(self, doc_id: str) -> None:
        self.storage.held.pop(original_key(doc_id), None)

    def raw_bytes(self, doc_id: str, index: int = 0) -> bytes:
        return self.storage.held[original_key(doc_id)][index].data


class MemoryArchiveStore(_InMemory, ArchiveStore):
    def __init__(self, bucket: str = "archive", *, versioning_enabled: bool = True) -> None:
        super().__init__(MemoryStorage(f"s3://{bucket}", versions=versioning_enabled))
        self.bucket = bucket


class MemoryLawRawStore(_InMemory, LawRawStore):
    def __init__(self) -> None:
        super().__init__(MemoryStorage("s3://law"))

    @property
    def objects(self) -> dict[str, bytes]:
        return {key: held[-1].data for key, held in self.storage.held.items()}
