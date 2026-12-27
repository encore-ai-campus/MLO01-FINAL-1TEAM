"""모델 교체 백업 공간: 교체마다 폴더 하나(`swap-<번호>/`)에 벡터 파일. 3일 뒤 저장소가 지우고, 저장소가 지우지 못하면 `cleanup` 이 지움."""
from pathlib import Path

from rag_pipeline.storage.address import store_uri
from rag_pipeline.storage.audit_archive import MEDIA_TYPE, file_sha256
from rag_pipeline.storage.ports import Storage


class SwapBackup:
    def __init__(self, storage: Storage) -> None:
        self._storage = storage

    def close(self) -> None:
        self._storage.close()

    def check(self) -> None:
        self._storage.check()

    def expires(self) -> bool:
        return self._storage.supports("expire")

    def put(self, swap_id: str, name: str, path: Path) -> str:
        """이름이 같으면 덮어씀: 백업이 끝나기 전에 끊긴 교체가 다시 올림. DB 에 적을 주소를 돌려줌."""
        key = f"swap-{swap_id}/{name}"
        # shortcut: S3 는 한 번에 올리는 파일이 5GB 까지(조각 240만 개쯤), 그보다 큰 회사가 생기면 나눠 올림
        self._storage.put(key, path, file_sha256(path), media_type=MEDIA_TYPE)
        return store_uri("swap", key)

    def fetch(self, swap_id: str, name: str, to: Path) -> None:
        self._storage.download(f"swap-{swap_id}/{name}", None, to)

    def delete(self, swap_id: str) -> int:
        """그 교체의 파일을 지난 판까지. 이미 없으면 0."""
        found = list(self._storage.scan(f"swap-{swap_id}/", with_leftovers=True))
        self._storage.delete(found)
        return len(found)
