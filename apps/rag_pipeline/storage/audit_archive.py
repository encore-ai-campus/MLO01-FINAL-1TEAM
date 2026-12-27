"""장기 감사 공간: 분기마다 Parquet 파일 하나를 3년 동안 고치거나 지울 수 없게 둠. 지우는 것은 버킷의 수명 규칙이고 앱은 지우지 않음."""
import hashlib
from datetime import datetime, timedelta
from pathlib import Path

from rag_pipeline.storage.address import pinned_key
from rag_pipeline.storage.ports import Storage, StorageContentError, StoredVersion, VersionRef, is_unpinned

KEEP = timedelta(days=1096)  # 3년(윤년이 든 3년보다 짧지 않게). 법정 기간이라 회사 설정이 아님
MEDIA_TYPE = "application/vnd.apache.parquet"


def file_sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class AuditArchive:
    """`locks` 가 거짓이면 이 계정이 지우지 못하는 것을 `build_audit_archive` 가 확인한 저장소."""

    def __init__(self, storage: Storage, *, locks: bool) -> None:
        self._storage, self._locks = storage, locks

    def close(self) -> None:
        self._storage.close()

    def put(self, key: str, path: Path, now: datetime) -> VersionRef:
        """이름이 같아도 새 판으로. 앞의 판은 잠금이 끝날 때까지 남음."""
        until = (now + KEEP).replace(microsecond=0) + timedelta(seconds=1) if self._locks else None
        version_id = self._storage.put(key, path, file_sha256(path), media_type=MEDIA_TYPE, lock_until=until)
        if is_unpinned(version_id):
            raise StorageContentError("The archive did not return a version")
        return VersionRef(f"{self._storage.url}/{key}", version_id)

    def latest(self, key: str) -> VersionRef | None:
        stored = self._storage.find(key)
        return None if stored is None or is_unpinned(stored.version_id) else VersionRef(f"{self._storage.url}/{key}", stored.version_id)

    def fetch(self, ref: VersionRef, to: Path, kept_since: datetime) -> StoredVersion:
        """그 판을 받음. `kept_since` 부터 3년의 잠금이 없으면 거절. 앞에서 받은 파일이 있으면 덮어씀."""
        key = pinned_key(self._storage.url, ref, "Audit archive")
        stored = self._storage.find(key, ref.version_id)
        if stored is None:
            raise StorageContentError("The archived file is gone")
        if self._locks and (stored.locked_until is None or stored.locked_until < kept_since + KEEP):
            raise StorageContentError("The archived file is not locked for the whole period")
        self._storage.download(key, ref.version_id, to)
        return stored
