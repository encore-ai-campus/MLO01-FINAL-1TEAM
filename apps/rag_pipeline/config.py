"""Shared environment settings for the pipeline HTTP app and worker."""
import math
import os
from dataclasses import dataclass, field
from functools import cached_property

from rag_pipeline.store_places import PLACES, store_urls
from rag_shared import embed_check
from rag_shared.age import DEFAULT_AGE_GRAPH_NAME, validate_age_graph_name, validate_graph_backend
from rag_shared.embed_tokens import EMBED_MAX_TOKENS, KURE_V3_TOKENIZER_SHA256
from rag_shared.env_config import health_urls
from rag_shared.internal_http import normalize_internal_token


DEFAULT_DB_POOL_MIN_SIZE = 1
DEFAULT_DB_POOL_MAX_SIZE = 8  # 워커의 배경 루프 일곱(worker.main) + 할 일이 없는 워커의 `take_over` 하나. 모자라면 새 작업을 가져가는 일도 기다리므로 루프를 더하면 함께 늘림
DEFAULT_S3_CONNECT_TIMEOUT_S = 5.0
DEFAULT_S3_READ_TIMEOUT_S = 15.0
DEFAULT_S3_IO_TIMEOUT_S = 30.0
S3_ATTEMPTS = 5  # 저장 한 번의 시도 수(재시도 포함). 아래의 가장 긴 시간을 셈하므로 환경 변수 `AWS_MAX_ATTEMPTS` 를 따르지 않음
DEFAULT_ARCHIVE_IO_TIMEOUT_S = 10.0
DEFAULT_AUTH_TIMEOUT_S = 3.0
DEFAULT_WORKER_POLL_S = 1.0
DEFAULT_WORKER_PLAN_RETRIES = 3
DEFAULT_WORKER_RETRY_DELAYS_S: tuple[int, ...] = (10, 30, 60, 300)
DEFAULT_EMBED_BATCH_SIZE = embed_check.BATCH
DEFAULT_RECONCILE_PERIOD_S = 300.0
DEFAULT_RECONCILE_STALE_MINUTES = 10
DEFAULT_SSE_POLL_S = 1.0
DEFAULT_CONVERT_MEMORY_MB = 512
DEFAULT_WORKER_METRICS_PORT = 9108


def _parse_retry_delays(name: str, raw: str | None, default: tuple[int, ...]) -> tuple[int, ...]:
    if raw is None:
        return default
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not part for part in parts):
        raise ValueError(f"{name}: 양의 정수 쉼표 목록이어야 합니다 ({raw!r})")
    values: list[int] = []
    for part in parts:
        try:
            value = int(part)
        except ValueError:
            raise ValueError(f"{name}: 양의 정수 쉼표 목록이어야 합니다 ({raw!r})") from None
        if value < 1:
            raise ValueError(f"{name}: 양의 정수 쉼표 목록이어야 합니다 ({raw!r})")
        values.append(value)
    return tuple(values)


@dataclass(frozen=True)
class Config:
    """환경 변수(이름은 필드 이름의 대문자). S3 의 접근 키는 boto3 가 `AWS_ACCESS_KEY_ID`·`AWS_SECRET_ACCESS_KEY` 에서 읽음."""
    database_url: str
    raw_bucket: str = ""             # 원본의 자리: 이 버킷이거나 아래 `original_store`(`rag_pipeline/store_places.py`)
    s3_endpoint_url: str | None = None  # RustFS 등. 비우면 AWS S3
    kms_key_id: str | None = None    # 운영 S3 의 SSE-KMS 키. RustFS 시험은 비움
    embed_tokenizer_path: str = ""   # 임베딩 토크나이저 파일. 없으면 시작하지 않음(계약 3.4)
    embed_tokenizer_sha256: str = KURE_V3_TOKENIZER_SHA256  # 그 파일의 기대 SHA-256. 다르면 시작하지 않음
    # 문서 처리 워커(rag_pipeline.worker)만 씀
    embed_base_url: str = "http://localhost:11434/v1"  # OpenAI 호환 임베딩 런타임(경계 계약 3.1)
    embed_model: str = "nlpai-lab/KURE-v3"
    embed_api_key: str = "unused"
    embed_timeout_s: float = 30.0    # 파이프라인 묶음 시간 제한(경계 계약 3.4)
    embed_health_urls: str = ""  # 임베딩을 돌리는 엔진의 상태 주소(쉼표로 여럿, vLLM 은 `/health`). 비우면 `<embed_base_url>/models`
    convert_memory_mb: int = DEFAULT_CONVERT_MEMORY_MB  # 문서 하나를 바꾸는 프로세스의 메모리 상한(Linux). 서버마다 다름
    worker_concurrency: int = 2      # 워커 수 W(pipeline.md §4.8 [제안: 백엔드 시작값])
    embed_slots: int = 1             # 파이프라인 전체 동시 임베딩 묶음 상한 C(§4.8)
    embed_max_tokens: int = EMBED_MAX_TOKENS
    chunk_archive_bucket: str | None = None
    law_raw_bucket: str | None = None  # 법령 원본(법제처의 답) 버킷. 작업 `law_sync` 만 씀
    lineage_lake_bucket: str | None = None  # 문서 이력 레이크 버킷(스트리밍이 쌓음). 작업 `purge_lineage_lake` · `compact_lineage_lake` 만 씀
    # 공간마다의 자리를 주소로(`s3://<버킷>` · `file:///<폴더>`). 위의 버킷 이름과 하나만 적음
    original_store: str | None = None
    chunk_archive_store: str | None = None
    law_raw_store: str | None = None
    lineage_lake_url: str | None = None
    audit_archive_store: str | None = None  # 장기 감사. 작업 `archive_quarters` 만 씀
    training_store: str | None = None  # 모델과 학습 자료. 작업 `build_training_data` 만 씀
    # S3 에서 원본의 판을 지우는 전용 열쇠. 작업 `purge_offboarded` 만 씀. 워커 · 접수 앱에는 주지 않음(16차 171줄: 업로드 역할에 판 삭제 권한 없음)
    original_purge_access_key_id: str | None = None
    original_purge_secret_access_key: str | None = field(default=None, repr=False)
    model_swap_store: str | None = None  # 모델 교체 백업. 명령 `rag_pipeline.embedding_swap` 만 씀
    # 접수 앱만 씀: APP01 에서 LOCAL 세션을 확인하는 주소 · 화면 주소 · CA 파일. 셋 다 비우면 익명 요청만(개발 인스턴스)
    auth_app_origin: str = ""
    auth_public_origin: str = ""
    auth_ca_file: str = ""
    settings_refresh_s: float = 5.0  # DB system_setting · department 스냅샷 폴링 주기
    pipe_settings_sync_token: str = field(default="", repr=False)  # 내부 동기화 경로 인증 토큰(비면 fail-closed 404)
    graph_backend: str = "pg"  # 쓰기 측 그래프 백엔드: 'pg' 또는 'age'
    age_graph_name: str = DEFAULT_AGE_GRAPH_NAME  # Apache AGE 그래프 이름(^[a-z_][a-z0-9_]{0,62}$)
    db_pool_min_size: int = DEFAULT_DB_POOL_MIN_SIZE
    db_pool_max_size: int = DEFAULT_DB_POOL_MAX_SIZE
    s3_connect_timeout_s: float = DEFAULT_S3_CONNECT_TIMEOUT_S
    s3_read_timeout_s: float = DEFAULT_S3_READ_TIMEOUT_S
    s3_io_timeout_s: float = DEFAULT_S3_IO_TIMEOUT_S
    archive_io_timeout_s: float = DEFAULT_ARCHIVE_IO_TIMEOUT_S
    auth_timeout_s: float = DEFAULT_AUTH_TIMEOUT_S
    worker_poll_s: float = DEFAULT_WORKER_POLL_S
    worker_plan_retries: int = DEFAULT_WORKER_PLAN_RETRIES
    worker_retry_delays_s: tuple[int, ...] = DEFAULT_WORKER_RETRY_DELAYS_S
    embed_batch_size: int = DEFAULT_EMBED_BATCH_SIZE
    embed_reference_path: str = ""   # 임베딩 모델의 기준 파일. 비우면 패키지 안 KURE-v3 의 값(`rag_shared/embed_check.py`)
    reconcile_period_s: float = DEFAULT_RECONCILE_PERIOD_S
    reconcile_stale_minutes: int = DEFAULT_RECONCILE_STALE_MINUTES
    sse_poll_s: float = DEFAULT_SSE_POLL_S
    worker_metrics_port: int = DEFAULT_WORKER_METRICS_PORT  # 워커의 `/metrics`. 0 이면 열지 않음
    worker_metrics_address: str = "127.0.0.1"  # 로그인 없이 열리므로 기본은 이 서버 안에서만

    def __post_init__(self) -> None:
        if "original" not in self.store_urls:
            raise ValueError("ORIGINAL_STORE(또는 RAW_BUCKET) 가 없습니다")
        if bool(self.original_purge_access_key_id) != bool(self.original_purge_secret_access_key):
            raise ValueError("ORIGINAL_PURGE_ACCESS_KEY_ID 와 ORIGINAL_PURGE_SECRET_ACCESS_KEY 는 함께 적어야 합니다")
        if isinstance(self.embed_max_tokens, bool) or self.embed_max_tokens < 1:
            raise ValueError("EMBED_MAX_TOKENS must be positive")
        # 0 이면 워커 없이 바로 끝나거나(W) 임베딩 슬롯을 끝없이 기다림(C). 시간 제한 0·음수는 묶음마다 실패, inf 는 상한 없음
        for name, value in (
            ("WORKER_CONCURRENCY", self.worker_concurrency),
            ("EMBED_SLOTS", self.embed_slots),
            ("CONVERT_MEMORY_MB", self.convert_memory_mb),
            ("PIPE_DB_POOL_MIN_SIZE", self.db_pool_min_size),
            ("PIPE_DB_POOL_MAX_SIZE", self.db_pool_max_size),
            ("WORKER_PLAN_RETRIES", self.worker_plan_retries),
            ("EMBED_BATCH_SIZE", self.embed_batch_size),
            ("RECONCILE_STALE_MINUTES", self.reconcile_stale_minutes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name}: 1 이상이어야 합니다 ({value})")
        if self.worker_metrics_port not in range(65536):
            raise ValueError(f"WORKER_METRICS_PORT: 0(끔) ~ 65535 여야 합니다 ({self.worker_metrics_port})")
        if self.db_pool_min_size > self.db_pool_max_size:
            raise ValueError(
                f"PIPE_DB_POOL_MIN_SIZE({self.db_pool_min_size}) must be <= PIPE_DB_POOL_MAX_SIZE({self.db_pool_max_size})"
            )
        for name, value in (
            ("PIPELINE_EMBED_TIMEOUT_S", self.embed_timeout_s),
            ("SETTINGS_REFRESH_S", self.settings_refresh_s),
            ("PIPE_S3_CONNECT_TIMEOUT_S", self.s3_connect_timeout_s),
            ("PIPE_S3_READ_TIMEOUT_S", self.s3_read_timeout_s),
            ("PIPE_S3_IO_TIMEOUT_S", self.s3_io_timeout_s),
            ("PIPE_ARCHIVE_IO_TIMEOUT_S", self.archive_io_timeout_s),
            ("PIPE_AUTH_TIMEOUT_S", self.auth_timeout_s),
            ("WORKER_POLL_S", self.worker_poll_s),
            ("RECONCILE_PERIOD_S", self.reconcile_period_s),
            ("PIPE_SSE_POLL_S", self.sse_poll_s),
        ):
            if isinstance(value, bool) or not 0 < value < math.inf:  # nan 은 비교가 거짓이라 여기서 걸림
                raise ValueError(f"{name}: 0 보다 큰 유한한 값이어야 합니다 ({value})")
        if self.longest_put_s >= self.reconcile_stale_minutes * 60:  # 돌고 있는 저장을 대조가 포기함
            raise ValueError(f"PIPE_S3_READ_TIMEOUT_S · PIPE_S3_CONNECT_TIMEOUT_S: 저장 한 번이 길어야 {self.longest_put_s:g}초라"
                             f" RECONCILE_STALE_MINUTES({self.reconcile_stale_minutes}분)보다 짧아야 합니다")
        if (not isinstance(self.worker_retry_delays_s, tuple) or not self.worker_retry_delays_s
                or any(isinstance(d, bool) or not isinstance(d, (int, float)) or not 0 < d < math.inf
                       for d in self.worker_retry_delays_s)):
            raise ValueError(f"WORKER_RETRY_DELAYS_S: 0 보다 큰 값의 비어 있지 않은 목록이어야 합니다 ({self.worker_retry_delays_s!r})")
        _ = self.embed_health
        normalize_internal_token(self.pipe_settings_sync_token, "PIPE_SETTINGS_SYNC_TOKEN")
        validate_graph_backend(self.graph_backend)
        validate_age_graph_name(self.age_graph_name)

    @cached_property
    def store_urls(self) -> dict[str, str]:
        """공간 → 저장소의 자리."""
        names = [name for place in PLACES.values() for name in place[:2] if name]
        return store_urls({name: getattr(self, name.lower()) for name in names})

    @property
    def embed_health(self) -> tuple[str, ...]:
        return health_urls(self.embed_health_urls, f"{self.embed_base_url.rstrip('/')}/models", env_name="EMBED_HEALTH_URLS")

    @property
    def original_purge_key(self) -> tuple[str, str] | None:
        return (self.original_purge_access_key_id, self.original_purge_secret_access_key) if self.original_purge_access_key_id else None

    @property
    def longest_put_s(self) -> float:
        """저장 한 번의 가장 긴 시간. S3 = 시도 5번 × (연결 + TLS 악수 + 보내기(둘의 제한은 연결과 같음) + 100-continue 기다림 1초 + 응답)
        + 시도 사이 1 + 2 + 4 + 8초. 기본값이면 170초. 폴더는 이 시간을 넘기면 스스로 그만둠."""
        return S3_ATTEMPTS * (3 * self.s3_connect_timeout_s + 1 + self.s3_read_timeout_s) + 15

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
        if e("ORIGINAL_PURGE_ACCESS_KEY_ID") and e("ORIGINAL_PURGE_ACCESS_KEY_ID") == e("AWS_ACCESS_KEY_ID"):
            raise ValueError("ORIGINAL_PURGE_ACCESS_KEY_ID: 보통 열쇠(AWS_ACCESS_KEY_ID)와 달라야 합니다")
        return cls(os.environ["DATABASE_URL"], e("RAW_BUCKET", ""),
                   e("S3_ENDPOINT_URL") or None, e("KMS_KEY_ID") or None,
                   e("EMBED_TOKENIZER_PATH", ""), e("EMBED_TOKENIZER_SHA256", KURE_V3_TOKENIZER_SHA256),
                   e("EMBED_BASE_URL", cls.embed_base_url), e("EMBED_MODEL", cls.embed_model), e("EMBED_API_KEY", cls.embed_api_key),
                   number("PIPELINE_EMBED_TIMEOUT_S", float, cls.embed_timeout_s),
                   embed_health_urls=e("EMBED_HEALTH_URLS", ""),
                   worker_concurrency=number("WORKER_CONCURRENCY", int, cls.worker_concurrency),
                   embed_slots=number("EMBED_SLOTS", int, cls.embed_slots),
                   convert_memory_mb=number("CONVERT_MEMORY_MB", int, cls.convert_memory_mb),
                   embed_max_tokens=number("EMBED_MAX_TOKENS", int, cls.embed_max_tokens),
                   chunk_archive_bucket=e("CHUNK_ARCHIVE_BUCKET") or None, law_raw_bucket=e("LAW_RAW_BUCKET") or None,
                   lineage_lake_bucket=e("LINEAGE_LAKE_BUCKET") or None,
                   original_store=e("ORIGINAL_STORE") or None, chunk_archive_store=e("CHUNK_ARCHIVE_STORE") or None,
                   law_raw_store=e("LAW_RAW_STORE") or None, lineage_lake_url=e("LINEAGE_LAKE_URL") or None,
                   audit_archive_store=e("AUDIT_ARCHIVE_STORE") or None, training_store=e("TRAINING_STORE") or None,
                   original_purge_access_key_id=e("ORIGINAL_PURGE_ACCESS_KEY_ID") or None,
                   original_purge_secret_access_key=e("ORIGINAL_PURGE_SECRET_ACCESS_KEY") or None,
                   model_swap_store=e("MODEL_SWAP_STORE") or None,
                   auth_app_origin=e("PIPE_AUTH_APP_ORIGIN", ""), auth_public_origin=e("PIPE_AUTH_PUBLIC_ORIGIN", ""),
                   auth_ca_file=e("PIPE_AUTH_CA_FILE", ""),
                   settings_refresh_s=number("SETTINGS_REFRESH_S", float, cls.settings_refresh_s),
                   pipe_settings_sync_token=normalize_internal_token(e("PIPE_SETTINGS_SYNC_TOKEN", ""), "PIPE_SETTINGS_SYNC_TOKEN"),
                   graph_backend=e("GRAPH_BACKEND", cls.graph_backend),
                   age_graph_name=e("AGE_GRAPH_NAME", cls.age_graph_name),
                   db_pool_min_size=number("PIPE_DB_POOL_MIN_SIZE", int, cls.db_pool_min_size),
                   db_pool_max_size=number("PIPE_DB_POOL_MAX_SIZE", int, cls.db_pool_max_size),
                   s3_connect_timeout_s=number("PIPE_S3_CONNECT_TIMEOUT_S", float, cls.s3_connect_timeout_s),
                   s3_read_timeout_s=number("PIPE_S3_READ_TIMEOUT_S", float, cls.s3_read_timeout_s),
                   s3_io_timeout_s=number("PIPE_S3_IO_TIMEOUT_S", float, cls.s3_io_timeout_s),
                   archive_io_timeout_s=number("PIPE_ARCHIVE_IO_TIMEOUT_S", float, cls.archive_io_timeout_s),
                   auth_timeout_s=number("PIPE_AUTH_TIMEOUT_S", float, cls.auth_timeout_s),
                   worker_poll_s=number("WORKER_POLL_S", float, cls.worker_poll_s),
                   worker_plan_retries=number("WORKER_PLAN_RETRIES", int, cls.worker_plan_retries),
                   worker_retry_delays_s=_parse_retry_delays("WORKER_RETRY_DELAYS_S", e("WORKER_RETRY_DELAYS_S"), cls.worker_retry_delays_s),
                   embed_batch_size=number("EMBED_BATCH_SIZE", int, cls.embed_batch_size),
                   embed_reference_path=e("EMBED_REFERENCE_PATH", ""),
                   reconcile_period_s=number("RECONCILE_PERIOD_S", float, cls.reconcile_period_s),
                   reconcile_stale_minutes=number("RECONCILE_STALE_MINUTES", int, cls.reconcile_stale_minutes),
                   sse_poll_s=number("PIPE_SSE_POLL_S", float, cls.sse_poll_s),
                   worker_metrics_port=number("WORKER_METRICS_PORT", int, cls.worker_metrics_port),
                   worker_metrics_address=e("WORKER_METRICS_ADDRESS") or cls.worker_metrics_address)
