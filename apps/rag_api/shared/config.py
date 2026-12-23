"""환경 변수 설정. 앱을 띄울 때 `Config.from_env()` 로 한 번 읽습니다.

환경 변수 이름은 필드 이름의 대문자입니다(예: `KEYWORD_TOP_K`). 초기값은 knowledge_engine 구현 계획 6절,
앱 값은 검색 API 계획 3.3·6절. 숫자·스위치 값은 여기, 메인기획 고정 문구·판별 패턴은 `rules/rules.yaml`(rules.md).
"""
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from functools import cached_property
from types import MappingProxyType
from typing import get_type_hints
from urllib.parse import urlsplit

from rag_api.shared.llm_options import OFFICIAL_URLS, is_loopback, origin, request_options
from rag_api.shared.llm_policy import TransferPolicy, load_transfer_policy
from rag_shared.age import DEFAULT_AGE_GRAPH_NAME, validate_age_graph_name, validate_graph_backend
from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256
from rag_shared.internal_http import https_origin, normalize_internal_token


DEFAULT_LAW_EF_SEARCH = 200
DEFAULT_LLM_MAX_TOKENS = 4096
DEFAULT_LLM_THINKING = ""
VALID_LLM_THINKING = frozenset({"", "disabled", "adaptive"})
VALID_ONTOLOGY_EXPANSION_MODES = frozenset({"flat", "hierarchical"})
VALID_R3_MODES = frozenset({"legacy", "evidence_set"})
VALID_QA_REWRITE_MODES = frozenset({"always", "heuristic", "off"})


@dataclass(frozen=True)
class Config:
    database_url: str = field(repr=False)  # 비밀번호가 들 수 있어 로그에 안 나오게
    embed_base_url: str = "http://localhost:11434/v1"
    embed_model: str = "nlpai-lab/KURE-v3"
    embed_api_key: str = field(default="unused", repr=False)
    embed_timeout_s: float = 0.5
    # 토크나이저 파일. 서버·파이프라인은 없으면 시작하지 않음(계약 3.4). 조각 길이 확인에는 파이프라인·시드만 씀
    embed_tokenizer_path: str = ""
    embed_tokenizer_sha256: str = KURE_V3_TOKENIZER_SHA256  # 그 파일의 기대 SHA-256(다르면 시작하지 않음, 계약 3.4). 모델을 바꿀 때 함께 바꿈
    embed_max_tokens: int = 1024  # 임베딩 입력 상한(`passage: ` 포함). 바꾸면 조각을 다시 쪼개야 함(3.5)
    vector_channel_enabled: bool = True
    ontology_expansion_enabled: bool = False
    ontology_expansion_mode: str = "flat"  # "flat" | "hierarchical" (원본 1.0 · 확장전용 · 대표사규 분리 레인)
    ontology_expansion_max_tokens: int = 20
    ontology_expansion_limit: int = 5  # 확장(동의어 토큰·대표 사규)에 쓰는 개념 수 상한(04 v2.1 4.3 expansion_limit). 개념 칩은 자르지 않음
    keyword_top_k: int = 20
    vector_top_k: int = 20
    law_ef_search: int = DEFAULT_LAW_EF_SEARCH  # 법령 벡터 HNSW 후보 폭(pg_backend PgLawIndex)
    rrf_k: int = 60
    rrf_weight_keyword: float = 1.0
    rrf_weight_expansion: float = 0.4  # hierarchical 확장 전용 토큰 레인 가중치(> 0)
    rrf_weight_related_docs: float = 0.25  # hierarchical 대표 사규 분리 레인 가중치(>= 0)
    rrf_weight_vector: float = 1.0
    rrf_weight_graph: float = 1.0
    graph_seed_docs: int = 3  # 그래프 채널이 앞뒤 단계를 볼 상위 문서 수
    graph_max_hops: int = 5  # 그래프 탐색 최대 홉 수(계약 3)
    graph_max_visited: int = 64  # 그래프 탐색 누적 방문 정점 상한(단일 씨앗 기준)
    graph_max_edges: int = 256  # 그래프 탐색 수집 간선 총량 상한
    graph_frontier_limit: int = 32  # Hop 당 프런티어 정점 상한
    graph_timeout_ms: int = 2000  # 그래프 탐색 SQL statement_timeout(ms)
    graph_path_acl_enabled: bool = False  # 경로 단위 ACL(P0-1, 결정 2 (나): Phase 2A 기본 False)
    graph_backend: str = "pg"  # 그래프 저장소 백엔드: 'pg' 또는 'age'
    age_graph_name: str = DEFAULT_AGE_GRAPH_NAME  # Apache AGE 그래프 이름(^[a-z_][a-z0-9_]{0,62}$)
    result_top_n: int = 20
    proximity_boost_enabled: bool = False
    rerank_enabled: bool = False
    discover_hint_limit: int = 3
    term_stats_refresh_s: float = 300.0
    ontology_refresh_s: float = 5.0  # 온톨로지 지문을 읽는 주기(경계 계약 2.6: 5초). 프로세스마다 돎
    settings_refresh_s: float = 5.0  # DB system_setting · department 스냅샷 폴링 주기(settings.md §1)
    pipe_sync_timeout_s: float = 3.0  # 팩 전환/조회 시 PIPE 내부 동기화 최대 대기(settings.md §3)
    pack_gate_recall5_min: float = 0.85  # 팩 전환 검증 게이트 Recall@5 하한(26차 3-2)
    pack_gate_citation_precision_min: float = 0.90  # 팩 전환 검증 게이트 Citation Precision 하한(26차 3-2)
    pack_gate_eval_max_age_days: int = 14  # 평가 결과 유효 기간(일, DB NOW() 기준, 26차 3-4)
    app_pipe_sync_origin: str = ""  # APP → PIPE 내부 동기화 HTTPS origin (3종 전부 설정 또는 전부 비움)
    app_pipe_sync_ca_file: str = ""
    app_pipe_sync_token: str = field(default="", repr=False)
    # 메인기획 규칙 값(rules.md). 값이 바뀌면 설정만 바꿈. 판정은 쓰는 모듈의 코드가 함
    # 근거 부족(R3, A46): 상위 N 청크의 질의 토큰 덮음 최댓값이나 벡터 1위 코사인이 기준보다 작으면 근거 부족(qa)
    insufficient_coverage_min: float = 0.40
    insufficient_cosine_min: float = 0.21  # 관련 법령(related_laws) 노출 하한도 같은 값(18차 회신 2절 2, 검색 · 답변 공통)
    insufficient_coverage_chunks: int = 10
    r3_mode: str = "legacy"  # "legacy" | "evidence_set" (LLM 투입 상위 5청크 + Multi-hop 합집합 구제)
    r3_evidence_union_min: float = 0.50  # evidence_set Multi-hop 합집합 덮음 하한(0~1)
    r3_evidence_single_min: float = 0.25  # evidence_set Multi-hop 단일 청크 최소 덮음(0~1)
    # 검색 응답(약속서 03A, 검색 API 계획 6절)
    snippet_chars: int = 200
    snippets_per_doc: int = 2
    reference_templates_max: int = 5
    # 낡은 문서 배지 `unverified`(경계 계약 4.11): 기준 시각 + 점검 주기(달력 개월) < 오늘. 정관·기본 거버넌스는 긴 주기(chapter_id 가 아래 장이고 official_policy)
    verify_interval_months: int = 6
    verify_long_interval_months: int = 12
    verify_long_interval_chapters: str = "ch01"  # 쉼표로 여럿
    expiry_notice_days: int = 30  # 문서 관리 종료 예정(flags.expiring) 기준 일수(1~365)
    # AI 답변(qa 계획 3.7)
    qa_evidence_chunks: int = 5  # 근거 후보 = retrieve 상위 청크 수. R2 "상위 근거 5개"와 같은 수
    qa_rewrite_mode: str = "always"  # "always" | "heuristic" | "off" (멀티턴 후속 질문 Rewrite 모드)
    qa_rewrite_timeout_s: float = 3.0  # 멀티턴 Query Rewrite 경량 LLM 시간 상한(0 < v <= llm_timeout_s)
    qa_rewrite_max_tokens: int = 128  # 멀티턴 Query Rewrite 최대 출력 토큰(>= 32)
    qa_history_prompt_turns: int = 4  # 답변 프롬프트 <CONVERSATION_HISTORY> 포함 최대 턴 수(>= 0)
    qa_history_include_assistant: bool = True  # 답변 프롬프트 <CONVERSATION_HISTORY>에 assistant 턴 포함 여부
    # 답변 LLM(OpenAI 호환, qa 계획 3.5·3.7). 주소가 비면 LLM 없이 대체 응답(시험이 실수로 실제 서버에 닿지 않게)
    llm_provider: str = "compatible"
    llm_options_profile: str = "standard"
    llm_transfer_policy_file: str = field(default="", repr=False)
    llm_base_url: str = ""
    llm_model: str = ""  # 주소가 있으면 필수
    llm_api_key: str = field(default="unused", repr=False)
    llm_timeout_s: float = 20.0  # QA 기준서(2026-12-01) 4절 권장 기본값. 넘으면 대체 응답. 운영 값은 분석 과제 2
    llm_max_tokens: int = DEFAULT_LLM_MAX_TOKENS  # 기본 출력 상한(구조화 JSON 잘림 방지)
    llm_temperature: float = 0.0
    llm_top_p: float = 0.9  # 기준서 4절
    llm_reasoning_effort: str = "none"  # 생각 모드 끄기. 빈 값이면 보내지 않음
    llm_thinking: str = DEFAULT_LLM_THINKING  # Anthropic thinking 모드("" | "disabled" | "adaptive")
    llm_max_concurrency: int = 1  # 프로세스당 동시 LLM 호출 수. LLM 서버가 실제로 동시에 처리하는 수에 맞춤
    llm_slot_wait_s: float = 2.0  # 자리가 안 나면 LLM_SATURATED 대체 응답. 백엔드 임시값(15-03)
    # 앱만 씀(기본값 있음)
    db_connect_timeout_s: float = 5.0  # 새 DB 연결 시간 제한. 넘으면 503(약속서 00 4.3)
    db_pool_size: int = 10  # 프로세스당 DB 연결 수(min=max, asyncpg 기본과 같음). 워커 수 × 이 값 ≤ max_connections 로 설치마다 맞춤
    embed_warmup_timeout_s: float = 3.0  # 시작 때 임베딩 미리 부르기 상한. 모델 올리기 약 1초, 시작을 오래 막지 않게
    rules_path: str = ""  # 메인기획 문구·패턴 파일. 빈 값이면 패키지 안 rules/rules.yaml

    def __post_init__(self):
        # 정책 숫자 범위. NaN·inf 도 막음(0 <= NaN 은 거짓)
        for name in (
            "insufficient_coverage_min",
            "insufficient_cosine_min",
            "r3_evidence_union_min",
            "r3_evidence_single_min",
            "pack_gate_recall5_min",
            "pack_gate_citation_precision_min",
        ):
            val = getattr(self, name)
            if isinstance(val, bool) or not (math.isfinite(val) and 0 <= val <= 1):
                raise ValueError(f"{name.upper()}: 0~1 이어야 합니다 ({val})")
        if self.ontology_expansion_mode not in VALID_ONTOLOGY_EXPANSION_MODES:
            raise ValueError(f"ONTOLOGY_EXPANSION_MODE: flat 또는 hierarchical 이어야 합니다 ({self.ontology_expansion_mode!r})")
        if self.r3_mode not in VALID_R3_MODES:
            raise ValueError(f"R3_MODE: legacy 또는 evidence_set 이어야 합니다 ({self.r3_mode!r})")
        if isinstance(self.rrf_weight_expansion, bool) or not (math.isfinite(self.rrf_weight_expansion) and self.rrf_weight_expansion > 0):
            raise ValueError(f"RRF_WEIGHT_EXPANSION: 0 보다 큰 유한한 값이어야 합니다 ({self.rrf_weight_expansion})")
        if isinstance(self.rrf_weight_related_docs, bool) or not (math.isfinite(self.rrf_weight_related_docs) and self.rrf_weight_related_docs >= 0):
            raise ValueError(f"RRF_WEIGHT_RELATED_DOCS: 0 이상 유한한 값이어야 합니다 ({self.rrf_weight_related_docs})")
        for name in ("term_stats_refresh_s", "ontology_refresh_s", "settings_refresh_s", "pipe_sync_timeout_s"):
            if not 0 < getattr(self, name) < math.inf:
                raise ValueError(f"{name.upper()}: 0 보다 큰 유한한 값이어야 합니다 ({getattr(self, name)})")
        if isinstance(self.pack_gate_eval_max_age_days, bool) or self.pack_gate_eval_max_age_days < 1:
            raise ValueError(f"PACK_GATE_EVAL_MAX_AGE_DAYS: 1 이상이어야 합니다 ({self.pack_gate_eval_max_age_days})")
        self.pipe_sync_enabled()
        for name in ("verify_interval_months", "verify_long_interval_months"):  # 0 이하면 모든 문서가 늘 낡음으로 나가거나 날짜가 거꾸로 감
            if getattr(self, name) < 1:
                raise ValueError(f"{name.upper()}: 1 이상이어야 합니다 ({getattr(self, name)})")
        if isinstance(self.expiry_notice_days, bool) or not 1 <= self.expiry_notice_days <= 365:
            raise ValueError(f"EXPIRY_NOTICE_DAYS: 1~365 이어야 합니다 ({self.expiry_notice_days})")
        if self.vector_channel_enabled:
            origin(self.embed_base_url, env_name="EMBED_BASE_URL")
        if self.llm_provider not in ("compatible", *OFFICIAL_URLS):
            raise ValueError("LLM_PROVIDER must be compatible, openai or anthropic")
        if self.llm_thinking not in VALID_LLM_THINKING:
            raise ValueError("LLM_THINKING must be empty, disabled or adaptive")
        if self.llm_url and self.llm_provider != "anthropic" and self.llm_thinking:
            raise ValueError("LLM_THINKING is only supported for anthropic")
        if self.llm_url:
            destination = origin(self.llm_url)
            if not self.llm_model.strip():
                raise ValueError("LLM_MODEL is required for generation")
            if self.llm_provider in OFFICIAL_URLS:
                if (destination != origin(OFFICIAL_URLS[self.llm_provider])
                        or urlsplit(self.llm_url).path.rstrip("/")
                        != urlsplit(OFFICIAL_URLS[self.llm_provider]).path):
                    raise ValueError("LLM_BASE_URL must match the official provider endpoint")
                if (not self.llm_api_key or self.llm_api_key == "unused"
                        or any(not 33 <= ord(c) <= 126 for c in self.llm_api_key)):
                    raise ValueError("LLM_API_KEY is required for the official provider")
            _ = self.llm_request_options
        if not 0 < self.llm_timeout_s < math.inf:  # nan 이면 시간 상한이 걸리지 않음
            raise ValueError(f"LLM_TIMEOUT_S: 0 보다 큰 유한한 값이어야 합니다 ({self.llm_timeout_s})")
        if self.qa_rewrite_mode not in VALID_QA_REWRITE_MODES:
            raise ValueError(f"QA_REWRITE_MODE: always, heuristic 또는 off 여야 합니다 ({self.qa_rewrite_mode!r})")
        if isinstance(self.qa_rewrite_timeout_s, bool) or not (
            math.isfinite(self.qa_rewrite_timeout_s) and 0 < self.qa_rewrite_timeout_s <= self.llm_timeout_s
        ):
            raise ValueError(
                f"QA_REWRITE_TIMEOUT_S: 0 보다 크고 LLM_TIMEOUT_S({self.llm_timeout_s}) 이하인 유한한 값이어야 합니다 ({self.qa_rewrite_timeout_s})"
            )
        if isinstance(self.qa_rewrite_max_tokens, bool) or self.qa_rewrite_max_tokens < 32:
            raise ValueError(f"QA_REWRITE_MAX_TOKENS: 32 이상이어야 합니다 ({self.qa_rewrite_max_tokens})")
        if isinstance(self.qa_history_prompt_turns, bool) or self.qa_history_prompt_turns < 0:
            raise ValueError(f"QA_HISTORY_PROMPT_TURNS: 0 이상이어야 합니다 ({self.qa_history_prompt_turns})")
        if not isinstance(self.qa_history_include_assistant, bool):
            raise ValueError(f"QA_HISTORY_INCLUDE_ASSISTANT: bool 이어야 합니다 ({self.qa_history_include_assistant!r})")
        if not 0 < self.llm_top_p <= 1:  # 0 이면 고를 낱말이 없음. nan 은 비교가 거짓이라 여기서 걸림
            raise ValueError(f"LLM_TOP_P: 0 보다 크고 1 이하여야 합니다 ({self.llm_top_p})")
        for name in ("llm_slot_wait_s", "llm_temperature"):  # 슬롯 대기 0 = 기다리지 않음. temperature nan 이면 요청마다 실패
            if not 0 <= getattr(self, name) < math.inf:
                raise ValueError(f"{name.upper()}: 0 이상 유한한 값이어야 합니다 ({getattr(self, name)})")
        for name in ("llm_max_tokens", "llm_max_concurrency", "embed_max_tokens", "ontology_expansion_limit",
                     "law_ef_search",
                     "graph_max_hops", "graph_max_visited", "graph_max_edges", "graph_frontier_limit", "graph_timeout_ms"):  # 동시 0 이면 모든 답변이 슬롯 초과
            val = getattr(self, name)
            if isinstance(val, bool) or val < 1:
                raise ValueError(f"{name.upper()}: 1 이상이어야 합니다 ({val})")
        validate_graph_backend(self.graph_backend)
        validate_age_graph_name(self.age_graph_name)
        # 크기 값·모델이 아직 없음(설계 §4.4). 켜면 시작하지 않음
        if self.proximity_boost_enabled:
            raise ValueError("PROXIMITY_BOOST_ENABLED: 근접성 보정 크기 값이 없어 켤 수 없습니다")
        if self.rerank_enabled:
            raise ValueError("RERANK_ENABLED: 재순위 모델이 없어 켤 수 없습니다")

    @cached_property
    def llm_request_options(self) -> Mapping[str, object]:
        return MappingProxyType(request_options(self))

    @cached_property
    def llm_transfer_policy(self) -> TransferPolicy:
        return load_transfer_policy(self.llm_transfer_policy_file)

    @property
    def llm_url(self) -> str:
        return self.llm_base_url or OFFICIAL_URLS.get(self.llm_provider, "")

    @property
    def llm_is_local(self) -> bool:
        return bool(self.llm_url and self.llm_provider == "compatible" and is_loopback(origin(self.llm_url)))

    @property
    def embed_is_local(self) -> bool:
        return is_loopback(origin(self.embed_base_url, env_name="EMBED_BASE_URL"))

    @property
    def long_interval_chapters(self) -> tuple[str, ...]:
        return tuple(c.strip() for c in self.verify_long_interval_chapters.split(",") if c.strip())

    @property
    def graph_budget(self):
        from rag_api.knowledge_engine.types import GraphBudget
        return GraphBudget(
            max_hops=self.graph_max_hops,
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
        kw = {}
        types = get_type_hints(cls)  # f.type 는 문자열일 수도 있어 실제 형으로 받음
        for f in fields(cls):
            raw = env.get(f.name.upper())
            if raw is not None:
                kw[f.name] = _parse(f.name.upper(), raw, types[f.name])
        if not kw.get("database_url"):  # 빈 값도 없음으로 봄: 비면 asyncpg 가 로컬 기본 PostgreSQL 에 붙으려 함
            raise ValueError("DATABASE_URL 이 없습니다")
        return cls(**kw)


def _parse(name: str, raw: str, typ: type):
    if typ is bool:
        if raw.lower() not in ("true", "false"):
            raise ValueError(f"{name}: true 또는 false 여야 합니다 ({raw!r})")
        return raw.lower() == "true"
    return typ(raw)
