"""모델 교체 백업 공간: 교체마다 폴더 하나(`swap-<번호>/`)에 벡터 파일. 3일 뒤 저장소의 만료 규칙이나 새벽 작업 `purge_swap_backup` 이 지움."""
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from rag_pipeline.storage.address import store_uri
from rag_pipeline.storage.ports import Storage, StorageAccessError, can_delete_own


class SwapBackup:
    def __init__(self, storage: Storage) -> None:
        self._storage = storage

    def close(self) -> None:
        self._storage.close()

    def check(self) -> None:
        self._storage.check()

    def can_write_and_delete(self) -> bool:
        """하나를 써서 지워 봄. 쓰지 못하면 `StorageError`."""
        return can_delete_own(self._storage)

    def expires(self) -> bool | None:
        """저장소가 저절로 지우는지. 만료 규칙을 볼 권한이 없으면 None."""
        try:
            return self._storage.supports("expire")
        except StorageAccessError:
            return None

    def put(self, swap_id: str, name: str, path: Path) -> str:
        """이름이 같으면 덮어씀: 백업이 끝나기 전에 끊긴 교체가 다시 올림. DB 에 적을 주소를 돌려줌."""
        from rag_pipeline.parquet_file import MEDIA_TYPE, file_sha256  # 늦게 부름: audit_archive.py 와 같은 까닭

        key = f"swap-{swap_id}/{name}"
        # shortcut: S3 는 한 번에 올리는 파일이 5GB 까지(조각 240만 개쯤), 그보다 큰 회사가 생기면 나눠 올림
        self._storage.put(key, path, file_sha256(path), media_type=MEDIA_TYPE)
        return store_uri("swap", key)

    def has(self, swap_id: str, names: Iterable[str]) -> bool:
        return all(self._storage.find(f"swap-{swap_id}/{name}") for name in names)

    def fetch(self, swap_id: str, name: str, to: Path) -> None:
        self._storage.download(f"swap-{swap_id}/{name}", None, to)

    def discard(self, swap_id: str) -> int:
        """그 교체의 파일을 지난 판까지. 이미 없으면 0."""
        return self._delete(f"swap-{swap_id}/", None)

    def delete_before(self, moment: datetime) -> int:
        """그 앞에 쓴 백업을 모두. 어느 교체의 것인지는 보지 않음(저장소의 만료 규칙과 같음)."""
        return self._delete("", moment)

    def _delete(self, folder: str, before: datetime | None) -> int:
        ours = (v for v in self._storage.scan(folder, with_leftovers=True) if v.key.startswith("swap-"))
        found = [v for v in ours if before is None or v.modified < before]
        self._storage.delete(found)
        return len(found)
