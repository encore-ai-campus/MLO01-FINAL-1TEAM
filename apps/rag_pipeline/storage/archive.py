"""공간 2(이전 판 조각 보관본)의 규칙. 판마다 이름 하나에 한 번만 쓰고, 읽을 때는 판 ID 와 SHA-256 으로 고정."""
import hashlib
from uuid import UUID

from rag_pipeline.storage.address import archive_key, archive_uri, pinned_key, same_place
from rag_pipeline.storage.ports import (
    Storage,
    StorageContentError,
    StorageDamagedError,
    StorageNotFoundError,
    StoredVersion,
    VersionRef,
    is_unpinned,
)


class ArchiveStore:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def close(self) -> None:
        self.storage.close()

    def check(self) -> None:
        self.storage.check()
        if not self.storage.supports("pins"):
            raise RuntimeError(f"보관본 저장소 {self.storage.url} 가 판 ID 를 주지 않습니다. CHUNK_ARCHIVE_BUCKET must have versioning enabled")

    def matches_uri(self, version_id: str | UUID, uri: str | None) -> bool:
        return same_place(uri, self.storage, "archive", archive_key(version_id))

    def put_once(self, version_id: str | UUID, data: bytes, sha256: str) -> VersionRef | None:
        """이미 있으면 내용을 읽지 않고 None. 부르는 쪽이 트랜잭션 밖에서 `latest_ref` · `read_pinned` 로 견줌."""
        put_version = self.storage.put(archive_key(version_id), data, sha256, media_type="application/json", create_once=True)
        if put_version is None:
            return None
        if is_unpinned(put_version):
            raise ValueError("Archive PUT did not return a VersionId")
        return VersionRef(archive_uri(version_id), put_version)

    def latest_ref(self, version_id: str | UUID) -> VersionRef:
        found = self.storage.find(archive_key(version_id))
        if found is None:
            raise StorageNotFoundError(f"Missing archive of {version_id}")
        if is_unpinned(found.version_id):
            raise StorageContentError("Archive object identity or checksum differs", cause_name="ValueError")
        return VersionRef(archive_uri(version_id), found.version_id)

    def read_pinned(self, ref: VersionRef, expected_sha256: str) -> bytes:
        key = pinned_key(ref, self.storage, "archive")
        try:
            with self.storage.open(key, ref.version_id) as opened:
                data = opened.read()
        except StorageDamagedError:
            raise StorageContentError("Archive checksum differs", cause_name="ValueError") from None
        if not self._is_intact(opened.stored, ref.version_id, data, expected_sha256):
            raise StorageContentError("Archive object identity or checksum differs", cause_name="ValueError")
        return data

    def read_all(self, version_id: str | UUID) -> list[bytes]:
        """그 이름으로 남은 모든 것. 퇴사자 폐기용."""
        found = self.storage.versions(archive_key(version_id))
        return [self.storage.read(v.key, None if is_unpinned(v.version_id) else v.version_id) for v in found]

    def remove(self, version_id: str | UUID) -> None:
        """그 이름으로 남은 모든 것을 되돌릴 수 없게 지움. 퇴사자 폐기용."""
        self.storage.delete(list(self.storage.versions(archive_key(version_id))))

    def _is_intact(self, stored: StoredVersion, version_id: str, data: bytes, expected_sha256: str) -> bool:
        if stored.version_id != version_id or stored.size != len(data):
            return False
        if self.storage.supports("checksum") and stored.sha256 != expected_sha256:
            return False
        return hashlib.sha256(data).hexdigest() == expected_sha256
