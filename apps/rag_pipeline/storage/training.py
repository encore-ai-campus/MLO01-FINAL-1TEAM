"""모델과 학습 자료의 공간: 한 번 만든 자료는 고치지 않음. 자료 파일과 그 설명서가 한 폴더. 지우는 것은 저장소의 수명 규칙."""
import hashlib
from pathlib import Path

from rag_pipeline.storage.ports import Storage, StorageContentError

MANIFEST = "manifest.json"


class TrainingStore:
    def __init__(self, storage: Storage) -> None:
        self._storage = storage

    def check(self) -> None:
        self._storage.check()

    def close(self) -> None:
        self._storage.close()

    def put(self, folder: str, rows: Path, manifest: bytes) -> str:
        """자료 → 설명서 차례로 올림: 설명서가 있으면 자료도 다 있음. 폴더의 주소."""
        from rag_pipeline.parquet_file import MEDIA_TYPE, file_sha256  # 늦게 부름: audit_archive.py 와 같은 까닭

        self._create(f"{folder}/{rows.name}", rows, file_sha256(rows), MEDIA_TYPE)
        self._create(f"{folder}/{MANIFEST}", manifest, hashlib.sha256(manifest).hexdigest(), "application/json")
        return f"{self._storage.url}/{folder}"

    def _create(self, key: str, body: bytes | Path, sha256: str, media_type: str) -> None:
        if self._storage.find(key) is not None or self._storage.put(key, body, sha256, media_type=media_type, create_once=self._storage.supports("create_once")) is None:
            raise StorageContentError("That training data already exists")
