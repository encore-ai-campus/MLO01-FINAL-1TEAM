"""장기 감사 공간: 분기마다 Parquet 파일 하나를 3년 동안 고치거나 지울 수 없게 둠. 지우는 것은 버킷의 수명 규칙이고 앱은 지우지 않음."""
import hashlib
from datetime import datetime, timedelta
from pathlib import Path

from rag_pipeline.storage.address import pinned_key, store_uri
from rag_pipeline.storage.ports import Storage, StorageContentError, StoredVersion, VersionRef, can_delete_own, is_unpinned

KEEP = timedelta(days=1096)  # 3년(윤년이 든 3년보다 짧지 않게). 법정 기간이라 회사 설정이 아님
MEDIA_TYPE = "application/vnd.apache.parquet"


def file_sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class AuditArchive:
    def __init__(self, storage: Storage) -> None:
        self._storage, self._locks = storage, True  # 잠그지 않아도 되는지는 `check` 만 정함

    def close(self) -> None:
        self._storage.close()

    def check(self) -> None:
        """고치거나 지울 수 없는 저장소만 받음: 누구도 풀 수 없는 잠금이 켜진 버킷, 아니면 이 계정이 쓴 것을 지우지 못하는 곳."""
        self._storage.check()
        if not self._storage.supports("versions"):  # 판이 없으면 같은 이름으로 덮어써 앞의 것을 잃음
            raise RuntimeError("AUDIT_ARCHIVE_STORE 는 지난 판을 남기는 저장소여야 합니다")
        self._locks = self._storage.supports("lock")
        if not self._locks and can_delete_own(self._storage):
            raise RuntimeError("AUDIT_ARCHIVE_STORE 에 쓴 것을 이 계정이 지울 수 있습니다. Object Lock 을 켠 버킷에 두거나, 이 계정이 지우지 못하게 해야 합니다")

    def put(self, key: str, path: Path, now: datetime) -> VersionRef:
        """이름이 같아도 새 판으로. 앞의 판은 잠금이 끝날 때까지 남음."""
        until = (now + KEEP).replace(microsecond=0) + timedelta(seconds=1) if self._locks else None
        version_id = self._storage.put(key, path, file_sha256(path), media_type=MEDIA_TYPE, lock_until=until)
        if is_unpinned(version_id):
            raise StorageContentError("The archive did not return a version")
        return VersionRef(store_uri("audit", key), version_id)

    def latest(self, key: str) -> VersionRef | None:
        stored = self._storage.find(key)
        return None if stored is None or is_unpinned(stored.version_id) else VersionRef(store_uri("audit", key), stored.version_id)

    def fetch(self, ref: VersionRef, to: Path, kept_since: datetime) -> StoredVersion:
        """그 판을 받음. `kept_since` 부터 3년의 잠금이 없으면 거절. 앞에서 받은 파일이 있으면 덮어씀."""
        key = pinned_key(ref, self._storage, "audit")
        stored = self._storage.find(key, ref.version_id)
        if stored is None:
            raise StorageContentError("The archived file is gone")
        if self._locks and not (stored.locked_until and stored.locked_until >= kept_since + KEEP):
            raise StorageContentError("The archived file is not locked for the whole period")
        self._storage.download(key, ref.version_id, to)
        return stored
