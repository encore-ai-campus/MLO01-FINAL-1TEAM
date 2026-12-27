"""한 폴더에 두는 시험용 저장소. 학습 자료의 공간이 쓰는 것만."""
from pathlib import Path


class FolderStorage:
    def __init__(self, root: Path):
        self.root, self.url = root, "s3://training-test"

    def supports(self, feature):
        return False

    def find(self, key, version_id=None):
        return self.root.joinpath(key) if self.root.joinpath(key).exists() else None

    def put(self, key, body, sha256, *, media_type, create_once=False, **_):
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else body.read_bytes())
        return "1"

    def close(self):
        pass
