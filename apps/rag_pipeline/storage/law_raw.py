"""법령 원본(법제처의 답 그대로) 보관 포트와 S3 구현(경계 계약 1.2: `law/<doc_code>/<law_version>.<형식>`)."""
import hashlib
from typing import Any, Protocol

from rag_pipeline.config import Config
from rag_pipeline.storage.s3 import _make_s3_client, put_new, read_object

CONTENT_TYPES = {"json": "application/json; charset=utf-8", "xml": "application/xml; charset=utf-8"}


def law_raw_key(doc_code: str, law_version: str, suffix: str) -> str:
    return f"law/{doc_code}/{law_version}.{suffix}"


class LawRawStore(Protocol):
    def put_once(self, key: str, data: bytes) -> str | None:
        """한 번 쓰면 바꾸지 않음. 저장한 주소, 같은 이름에 다른 글이 이미 있으면 None. 같은 글이 있으면 그 주소."""
        ...

    def close(self) -> None: ...


class S3LawRawStore:
    def __init__(self, client: Any, bucket: str, *, kms_key_id: str | None = None) -> None:
        self._client, self.bucket = client, bucket
        self._encryption = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key_id} if kms_key_id else {}

    def close(self) -> None:
        self._client.close()

    def put_once(self, key: str, data: bytes) -> str | None:
        kind = CONTENT_TYPES[key.rpartition(".")[2]]
        written = put_new(self._client, data, hashlib.sha256(data).hexdigest(), Bucket=self.bucket, Key=key, ContentType=kind,
                          **self._encryption)
        if written is None and read_object(self._client, Bucket=self.bucket, Key=key) != data:
            return None
        return f"s3://{self.bucket}/{key}"


def build_law_raw_store(cfg: Config, bucket: str) -> S3LawRawStore:
    return S3LawRawStore(_make_s3_client(cfg), bucket, kms_key_id=cfg.kms_key_id)
