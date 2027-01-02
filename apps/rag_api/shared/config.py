"""환경 변수 설정. 앱을 띄울 때 `Config.from_env()` 로 한 번 읽습니다.

환경 변수 이름은 필드 이름의 대문자입니다(예: `EMBED_TIMEOUT_S`). 서버가 버티는 한도와 설치 값은 여기, 질문을 가르는 낱말·패턴은 `rules/rules.yaml`(rules.md), 회사가 바꾸는 값과 문구는 DB 설정(`rag_shared/policy_settings`).
"""
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from rag_shared.age import DEFAULT_AGE_GRAPH_NAME, validate_age_graph_name, validate_graph_backend
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256
from rag_shared.internal_http import https_origin, normalize_internal_token
from rag_shared.env_config import check_counts, env_values, health_urls, is_loopback, origin
from rag_shared.llm_config import LLMConfig


DEFAULT_LAW_EF_SEARCH = 200


@dataclass(frozen=True)
class Config(LLMConfig):  # LLM 의 필드와 검사는 LLMConfig
    database_url: str = field(repr=False)  # 비밀번호가 들 수 있어 로그에 안 나오게
    embed_base_url: str = "http://localhost:11434/v1"
    embed_health_urls: str = ""  # 임베딩을 돌리는 엔진의 상태 주소(쉼표로 여럿, vLLM 은 `/health`). 비우면 `<embed_base_url>/models`
    embed_model: str = "nlpai-lab/KURE-v3"
    embed_api_key: str = field(default="unused", repr=False)
    embed_timeout_s: float = 0.5
    # 토크나이저 파일. 서버·파이프라인은 없으면 시작하지 않음(계약 3.4). 조각 길이 확인에는 파이프라인·시드만 씀
    embed_tokenizer_path: str = ""
    embed_tokenizer_sha256: str = KURE_V3_TOKENIZER_SHA256  # 그 파일의 기대 SHA-256(다르면 시작하지 않음, 계약 3.4). 모델을 바꿀 때 함께 바꿈
    embed_reference_path: str = ""  # 임베딩 모델의 기준 파일. 비우면 패키지 안 KURE-v3 의 값(`rag_shared/embed_check.py`). 모델을 바꿀 때 함께 바꿈
    embed_max_tokens: int = 1024  # 임베딩 입력 상한(`passage: ` 포함). 바꾸면 조각을 다시 쪼개야 함(3.5)
    vector_channel_enabled: bool = True
    law_ef_search: int = DEFAULT_LAW_EF_SEARCH  # 법령 벡터 HNSW 후보 폭(pg_backend PgLawIndex)
    graph_max_visited: int = 64  # 그래프 탐색 누적 방문 정점 상한(단일 씨앗 기준)
    graph_max_edges: int = 256  # 그래프 탐색 수집 간선 총량 상한
    graph_frontier_limit: int = 32  # Hop 당 프런티어 정점 상한
    graph_timeout_ms: int = 2000  # 그래프 탐색 SQL statement_timeout(ms)
    graph_backend: str = "pg"  # 그래프 저장소 백엔드: 'pg' 또는 'age'
    age_graph_name: str = DEFAULT_AGE_GRAPH_NAME  # Apache AGE 그래프 이름(^[a-z_][a-z0-9_]{0,62}$)
    term_stats_refresh_s: float = 300.0
    ontology_refresh_s: float = 5.0  # 온톨로지 지문을 읽는 주기(경계 계약 2.6: 5초). 프로세스마다 돎
    settings_refresh_s: float = 5.0  # DB system_setting · department 스냅샷 폴링 주기(settings.md §1)
    pipe_sync_timeout_s: float = 3.0  # 팩 전환/조회 시 PIPE 내부 동기화 최대 대기(settings.md §3)
    app_pipe_sync_origin: str = ""  # APP → PIPE 내부 동기화 HTTPS origin (3종 전부 설정 또는 전부 비움)
    app_pipe_sync_ca_file: str = ""
    app_pipe_sync_token: str = field(default="", repr=False)
    # AI 답변(qa 계획 3.7)
    qa_rewrite_timeout_s: float = 3.0  # 멀티턴 Query Rewrite 경량 LLM 시간 상한(0 < v <= llm_timeout_s)
    qa_rewrite_max_tokens: int = 128  # 멀티턴 Query Rewrite 최대 출력 토큰(>= 32)
    # 앱만 씀(기본값 있음)
    db_connect_timeout_s: float = 5.0  # 새 DB 연결 시간 제한. 넘으면 503(약속서 00 4.3)
    db_pool_size: int = 10  # 프로세스당 DB 연결 수(min=max, asyncpg 기본과 같음). 워커 수 × 이 값 ≤ max_connections 로 설치마다 맞춤
    embed_warmup_timeout_s: float = 3.0  # 시작 때 임베딩 미리 부르기 상한. 모델 올리기 약 1초, 시작을 오래 막지 않게
    rules_path: str = ""  # 질문을 가르는 낱말·패턴 파일. 빈 값이면 패키지 안 rules/rules.yaml

    def __post_init__(self):
        # 숫자 범위. NaN·inf 도 막음(0 < NaN 은 거짓)
        for name in ("term_stats_refresh_s", "ontology_refresh_s", "settings_refresh_s", "pipe_sync_timeout_s"):
            if not 0 < getattr(self, name) < math.inf:
                raise ValueError(f"{name.upper()}: 0 보다 큰 유한한 값이어야 합니다 ({getattr(self, name)})")
        self.pipe_sync_enabled()
        if self.vector_channel_enabled:
            origin(self.embed_base_url, env_name="EMBED_BASE_URL")
            _ = self.embed_health
        super().__post_init__()
        if isinstance(self.qa_rewrite_timeout_s, bool) or not (
            math.isfinite(self.qa_rewrite_timeout_s) and 0 < self.qa_rewrite_timeout_s <= self.llm_timeout_s
        ):
            raise ValueError(
                f"QA_REWRITE_TIMEOUT_S: 0 보다 크고 LLM_TIMEOUT_S({self.llm_timeout_s}) 이하인 유한한 값이어야 합니다 ({self.qa_rewrite_timeout_s})"
            )
        if isinstance(self.qa_rewrite_max_tokens, bool) or self.qa_rewrite_max_tokens < 32:
            raise ValueError(f"QA_REWRITE_MAX_TOKENS: 32 이상이어야 합니다 ({self.qa_rewrite_max_tokens})")
        check_counts(self, ("embed_max_tokens", "law_ef_search", "graph_max_visited", "graph_max_edges", "graph_frontier_limit", "graph_timeout_ms"))
        validate_graph_backend(self.graph_backend)
        validate_age_graph_name(self.age_graph_name)

    @property
    def embed_health(self) -> tuple[str, ...]:
        return health_urls(self.embed_health_urls, f"{self.embed_base_url.rstrip('/')}/models", env_name="EMBED_HEALTH_URLS")

    @property
    def embed_is_local(self) -> bool:
        return is_loopback(origin(self.embed_base_url, env_name="EMBED_BASE_URL"))

    def graph_budget(self, max_hops: int):
        from rag_api.knowledge_engine.types import GraphBudget
        return GraphBudget(
            max_hops=max_hops,
            max_visited_vertices=self.graph_max_visited,
            max_edges=self.graph_max_edges,
            frontier_limit=self.graph_frontier_limit,
            statement_timeout_ms=self.graph_timeout_ms,
        )

    def pipe_sync_enabled(self) -> bool:
        """APP → PIPE 내부 동기화 설정 3종은 함께 채우거나 함께 비웁니다(부분 설정 시 기동 실패)."""
        vals = (
            self.app_pipe_sync_origin.strip(),
            self.app_pipe_sync_ca_file.strip(),
            normalize_internal_token(self.app_pipe_sync_token, "APP_PIPE_SYNC_TOKEN"),
        )
        if any(vals) and not all(vals):
            raise ValueError("Set APP_PIPE_SYNC_ORIGIN, APP_PIPE_SYNC_CA_FILE and APP_PIPE_SYNC_TOKEN together")
        if all(vals):
            https_origin(self.app_pipe_sync_origin, "APP_PIPE_SYNC_ORIGIN")
        return all(vals)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Config":
        kw = env_values(cls, env)
        if not kw.get("database_url"):  # 빈 값도 없음으로 봄: 비면 asyncpg 가 로컬 기본 PostgreSQL 에 붙으려 함
            raise ValueError("DATABASE_URL 이 없습니다")
        return cls(**kw)
