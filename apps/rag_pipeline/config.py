"""Shared environment settings for the pipeline HTTP app and worker."""
import math
import os
from dataclasses import dataclass, field

from rag_shared.age import validate_age_graph_name, validate_graph_backend
from rag_shared.embed_tokens import EMBED_MAX_TOKENS, KURE_V3_TOKENIZER_SHA256
from rag_shared.internal_http import normalize_internal_token


@dataclass(frozen=True)
class Config:
    """환경 변수(이름은 필드 이름의 대문자). 원천 버킷 접근 키는 boto3 가 `AWS_ACCESS_KEY_ID`·`AWS_SECRET_ACCESS_KEY` 에서 읽음."""
    database_url: str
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
    # 접수 앱만 씀: APP01 에서 LOCAL 세션을 확인하는 주소 · 화면 주소 · CA 파일. 셋 다 비우면 익명 요청만(개발 인스턴스)
    auth_app_origin: str = ""
    auth_public_origin: str = ""
    auth_ca_file: str = ""
    settings_refresh_s: float = 5.0  # DB system_setting · department 스냅샷 폴링 주기
    pipe_settings_sync_token: str = field(default="", repr=False)  # 내부 동기화 경로 인증 토큰(비면 fail-closed 404)
    graph_backend: str = "pg"  # 쓰기 측 그래프 백엔드: 'pg' 또는 'age'
    age_graph_name: str = "rag_graph"  # Apache AGE 그래프 이름(^[a-z_][a-z0-9_]{0,62}$)

    def __post_init__(self) -> None:
        if self.chunk_archive_bucket is not None and self.chunk_archive_bucket == self.raw_bucket:
            raise ValueError("CHUNK_ARCHIVE_BUCKET must be separate from RAW_BUCKET")
        if self.embed_max_tokens < 1:
            raise ValueError("EMBED_MAX_TOKENS must be positive")
        # 0 이면 워커 없이 바로 끝나거나(W) 임베딩 슬롯을 끝없이 기다림(C). 시간 제한 0·음수는 묶음마다 실패, inf 는 상한 없음
        for name, value in (("WORKER_CONCURRENCY", self.worker_concurrency), ("EMBED_SLOTS", self.embed_slots)):
            if value < 1:
                raise ValueError(f"{name}: 1 이상이어야 합니다 ({value})")
        if not 0 < self.embed_timeout_s < math.inf:  # nan 은 비교가 거짓이라 여기서 걸림
            raise ValueError(f"PIPELINE_EMBED_TIMEOUT_S: 0 보다 큰 유한한 값이어야 합니다 ({self.embed_timeout_s})")
        if not 0 < self.settings_refresh_s < math.inf:
            raise ValueError(f"SETTINGS_REFRESH_S: 0 보다 큰 유한한 값이어야 합니다 ({self.settings_refresh_s})")
        normalize_internal_token(self.pipe_settings_sync_token, "PIPE_SETTINGS_SYNC_TOKEN")
        validate_graph_backend(self.graph_backend)
        validate_age_graph_name(self.age_graph_name)

    def pipe_auth_enabled(self) -> bool:
        """PIPE 인증 설정 셋(PIPE_AUTH_*)은 함께 채우거나 함께 비움. 접수 앱 시작만 부름(워커는 쓰지 않음)"""
        settings = (self.auth_app_origin, self.auth_public_origin, self.auth_ca_file)
        if any(settings) and not all(settings):
            raise ValueError("Set PIPE_AUTH_APP_ORIGIN, PIPE_AUTH_PUBLIC_ORIGIN and PIPE_AUTH_CA_FILE together")
        return any(settings)

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get

        def number(name: str, typ: type, default):  # int("abc") 의 글에는 변수 이름이 없어 이름을 붙임. 빈 값도 거부
            raw = e(name)
            try:
                return default if raw is None else typ(raw)
            except ValueError:
                raise ValueError(f"{name}: {'정수' if typ is int else '수'}여야 합니다 ({raw!r})") from None
        return cls(os.environ["DATABASE_URL"], os.environ["RAW_BUCKET"],
                   e("S3_ENDPOINT_URL") or None, e("KMS_KEY_ID") or None,
                   e("EMBED_TOKENIZER_PATH", ""), e("EMBED_TOKENIZER_SHA256", KURE_V3_TOKENIZER_SHA256),
                   e("EMBED_BASE_URL", cls.embed_base_url), e("EMBED_MODEL", cls.embed_model), e("EMBED_API_KEY", cls.embed_api_key),
                   number("PIPELINE_EMBED_TIMEOUT_S", float, cls.embed_timeout_s),
                   number("WORKER_CONCURRENCY", int, cls.worker_concurrency), number("EMBED_SLOTS", int, cls.embed_slots),
                   embed_max_tokens=int(e("EMBED_MAX_TOKENS", cls.embed_max_tokens)),
                   chunk_archive_bucket=e("CHUNK_ARCHIVE_BUCKET") or None,
                   auth_app_origin=e("PIPE_AUTH_APP_ORIGIN", ""), auth_public_origin=e("PIPE_AUTH_PUBLIC_ORIGIN", ""),
                   auth_ca_file=e("PIPE_AUTH_CA_FILE", ""),
                   settings_refresh_s=number("SETTINGS_REFRESH_S", float, cls.settings_refresh_s),
                   pipe_settings_sync_token=normalize_internal_token(e("PIPE_SETTINGS_SYNC_TOKEN", ""), "PIPE_SETTINGS_SYNC_TOKEN"),
                   graph_backend=e("GRAPH_BACKEND", cls.graph_backend),
                   age_graph_name=e("AGE_GRAPH_NAME", cls.age_graph_name))
