"""법령 원본(법제처의 답 그대로)의 규칙(경계 계약 1.3: `law/<doc_code>/<law_version>.<형식>`, 한 번 쓴 것은 바꾸지 않음)."""
import hashlib

from rag_pipeline.storage.address import store_uri
from rag_pipeline.storage.ports import Storage

CONTENT_TYPES = {"json": "application/json; charset=utf-8", "xml": "application/xml; charset=utf-8"}


def law_raw_key(doc_code: str, law_version: str, suffix: str) -> str:
    return f"law/{doc_code}/{law_version}.{suffix}"


class LawRawStore:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def close(self) -> None:
        self.storage.close()

    def check(self) -> None:
        self.storage.check()

    def put_once(self, key: str, data: bytes) -> str | None:
        """저장한 주소, 같은 이름에 다른 글이 이미 있으면 None. 같은 글이 있으면 그 주소."""
        written = self.storage.put(key, data, hashlib.sha256(data).hexdigest(), media_type=CONTENT_TYPES[key.rpartition(".")[2]],
                                   create_once=True)
        if written is None and self.storage.read(key) != data:
            return None
        return store_uri("law", key)
