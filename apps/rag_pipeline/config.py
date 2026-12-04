"""Shared environment settings for the pipeline HTTP app and worker."""
import os
from dataclasses import dataclass

from rag_shared.embed_tokens import EMBED_MAX_TOKENS, KURE_V3_TOKENIZER_SHA256


@dataclass(frozen=True)
class Config:
    """환경 변수(이름은 필드 이름의 대문자). 원천 버킷 접근 키는 boto3 가 `AWS_ACCESS_KEY_ID`·`AWS_SECRET_ACCESS_KEY` 에서 읽음."""
    database_url: str
    active_packs: str
    raw_bucket: str                  # 원천 버킷 이름
    s3_endpoint_url: str | None = None  # RustFS 등. 비우면 AWS S3
    kms_key_id: str | None = None    # 운영 S3 의 SSE-KMS 키. RustFS 시험은 비움
    embed_tokenizer_path: str = ""   # 임베딩 토크나이저 파일. 없으면 시작하지 않음(계약 3.4)
    embed_tokenizer_sha256: str = KURE_V3_TOKENIZER_SHA256  # 그 파일의 기대 SHA-256. 다르면 시작하지 않음
    # 문서 처리 워커(rag_pipeline.worker)만 씀
    embed_base_url: str = "http://localhost:11434/v1"  # OpenAI 호환 임베딩 런타임(경계 계약 3.1)
    embed_model: str = "nlpai-lab/KURE-v3"
    embed_api_key: str = "unused"
    embed_timeout_s: float = 30.0    # 파이프라인 묶음 시간 제한(경계 계약 3.4)
    worker_concurrency: int = 2      # 워커 수 W(pipeline.md §4.8 [제안: 백엔드 시작값])
    embed_slots: int = 1             # 파이프라인 전체 동시 임베딩 묶음 상한 C(§4.8)
    embed_max_tokens: int = EMBED_MAX_TOKENS
    chunk_archive_bucket: str | None = None

    def __post_init__(self) -> None:
        if self.chunk_archive_bucket is not None and self.chunk_archive_bucket == self.raw_bucket:
            raise ValueError("CHUNK_ARCHIVE_BUCKET must be separate from RAW_BUCKET")
        if self.embed_max_tokens < 1:
            raise ValueError("EMBED_MAX_TOKENS must be positive")

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        return cls(os.environ["DATABASE_URL"], os.environ["ACTIVE_PACKS"], os.environ["RAW_BUCKET"],
                   e("S3_ENDPOINT_URL") or None, e("KMS_KEY_ID") or None,
                   e("EMBED_TOKENIZER_PATH", ""), e("EMBED_TOKENIZER_SHA256", KURE_V3_TOKENIZER_SHA256),
                   e("EMBED_BASE_URL", cls.embed_base_url), e("EMBED_MODEL", cls.embed_model), e("EMBED_API_KEY", cls.embed_api_key),
                   float(e("PIPELINE_EMBED_TIMEOUT_S", cls.embed_timeout_s)), int(e("WORKER_CONCURRENCY", cls.worker_concurrency)),
                   int(e("EMBED_SLOTS", cls.embed_slots)),
                   embed_max_tokens=int(e("EMBED_MAX_TOKENS", cls.embed_max_tokens)),
                   chunk_archive_bucket=e("CHUNK_ARCHIVE_BUCKET") or None)
