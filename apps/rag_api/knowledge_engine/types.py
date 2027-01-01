"""knowledge_engine 안쪽 형. 밖에 내보내는 계약(Pydantic)은 `contracts/` 가 따로 둡니다."""
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, NamedTuple
from uuid import UUID

from rag_shared.models.inline import InlineModel
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings.search_tuning import SearchTuning


@dataclass(frozen=True)
class Ranker:
    version: int
    model: InlineModel


@dataclass(frozen=True)
class RetrievalQuery:
    text: str
    strategy: Literal["hybrid", "graph_hybrid"] = "hybrid"  # 요청이 아니라 부르는 쪽(서버 코드)이 정함
    dept_filter: tuple[str, ...] = ()  # 소관 부서(dept_owner). 열람 조건 위에 더함
    doc_types: tuple[str, ...] = ()
    include_benchmark: bool = False
    doc_ids: tuple[str, ...] = ()  # 사용자가 고른 문서 안에서만(qa 5-13). 열람 조건 위에 더함
    law_min: float | None = None  # 관련 법령(참고)도 같은 질의로 따로 찾을 때의 유사도 하한(경계 계약 4.15, 회사 설정 `answer_evidence.similarity_min`). None 이면 찾지 않음. 검색 첫 쪽·답변 첫 찾기만
    gate: Gate = field(kw_only=True)  # 기본값 없음: 빠뜨리면 오류. OJT 추천 질문에서 온 질문은 DERIVE(설정 계획 v0.2 4절 D)
    tuning: SearchTuning = field(kw_only=True)  # 기본값 없음: 회사 설정 `search_tuning` 한 벌 그대로
    law_text: str | None = None  # None 이면 text 와 동일. 멀티턴 rule_rewrite 폴백 시 법령만 원 질문 유지
    question_text: str | None = None  # text 에 앞 대화가 섞였을 때의 이번 질문. None 이면 섞이지 않음
    ranker: Ranker | None = None  # 후보의 차례를 정하는 모델. 답변만 넘김: 검색 화면은 견줘 본 적이 없어 늘 규칙
    on_embed: Callable[[str], None] | None = None  # 원격 임베딩 전송 기록 콜백(검색 실패 시에도 감사 누락 방지)


@dataclass(frozen=True)
class DocMeta:
    doc_id: str
    title: str
    doc_version: str
    doc_type: str
    source_tier: int
    dept_owner: str
    effective_from: date
    version_id: UUID  # 현행 버전(약속서 03A version_id)
    security_level: str | None = None  # internal egress classification


@dataclass
class RetrievedChunk:
    chunk_id: str
    section_path: str
    content: str
    lexemes: list[str]  # tsvector_to_array(tsv)
    doc: DocMeta
    # 점수 원값은 search·qa 안에서만 씁니다. 응답에 내지 않습니다(설계 §2.2: 권한 밖 단어 빈도를 짐작할 수 있음)
    bm25: float | None = None        # BM25 점수(클수록 잘 맞음). 키워드 채널에 없거나 토큰이 하나도 안 맞으면 None
    keyword_rank: int | None = None  # 키워드 목록 순위(1부터)
    matched_tokens: int = 0          # 키워드 질의 토큰 중 lexemes 에 있는 수
    cosine: float | None = None      # 벡터 채널에 없으면 None
    vector_rank: int | None = None   # 벡터 채널 목록 순위(1부터, 응답 비노출 · MLOps Phase 0 Feature)
    graph_rank: int | None = None    # 그래프 채널(graph_hybrid) 목록 순위
    rrf: float = 0.0
    final: float = 0.0               # 지금은 rrf 와 같음(개념 일치 가산점 자리)


@dataclass(frozen=True)
class MatchedConcept:
    """질의와 맞은 개념(설계 §4.5). 대표 사규(related_doc_ids)는 권한 밖 문서 ID 가 있어 담지 않습니다."""
    concept_id: str
    canonical_term: str
    synonyms: tuple[str, ...]
    description: str


@dataclass(frozen=True)
class KeywordToken:
    token: str
    source: Literal["query", "canonical", "synonym"]  # 원래 질의어·대표어·동의어
    concept_id: str | None = None


@dataclass(frozen=True)
class Trace:
    """검색 추적(architecture.md 7.2 중 이번 단계 분량)."""
    dict_version: str
    keyword_tokens: tuple[KeywordToken, ...]  # 키워드 채널에 넣은 토큰과 출처
    keyword_hits: int  # 열람 조건을 건 SQL 이 돌려준 수(대표 사규 포함)
    vector_hits: int
    graph_hits: int = 0
    ms: dict[str, int] = field(default_factory=dict, compare=False)  # 구간마다 걸린 시간. `vector` 는 임베딩을 기다린 시간을 넣은 값
    embedding: list[str] = field(default_factory=list, compare=False)  # 원격 임베딩에 보낸 것(`embed_egress.SENT`). 임베딩을 부를 때마다 하나


@dataclass(frozen=True)
class Status:
    is_fallback: bool = False
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RelatedLaw:
    """관련 법령(참고) 한 건(경계 계약 4.15): 법령마다 가장 잘 맞는 조각 하나. 사내 결과(chunks)·근거와 섞지 않습니다."""
    doc_code: str
    title: str
    law_version: str
    section_path: str
    text: str  # 조각 앞 `display.snippet_chars` 자
    effective_from: date


@dataclass(frozen=True)
class RetrievalResult:
    chunks: list[RetrievedChunk]
    matched_concepts: list[MatchedConcept]
    trace: Trace
    status: Status
    # 벡터 채널 1위 청크의 코사인(근거 부족 판정, qa.md §2). 합친 결과 밖으로 밀려도 남도록 따로 둠.
    # 벡터 채널을 안 돌았거나(is_fallback) 후보가 없으면 None. 점수 원값이라 응답에 내지 않습니다(설계 §2.2)
    vector_top1_cosine: float | None = None
    related_laws: list[RelatedLaw] = field(default_factory=list)  # `law_min` 을 줄 때만 채움
    ranked_by: int | None = None  # 후보의 차례를 정한 모델의 판. None 이면 규칙


@dataclass(frozen=True)
class DiscoverHint:
    """존재 공개 안내(설계 §3). 협조전 문구는 부르는 쪽이 rules 에서 붙입니다."""
    doc_id: str
    title: str
    dept_name: str  # departments.default_name. 응답의 표시 이름은 부르는 쪽이 활성 팩 라벨로(약속서 00 5절)
    dept_owner: str


@dataclass(frozen=True)
class GraphQuery:
    """협업 그래프 조회 한 번(`procedure_graph`)."""
    doc_ids: Sequence[str]
    gate: Gate = field(kw_only=True)
    hops: int = field(kw_only=True)


@dataclass(frozen=True)
class GraphSeed:
    """그래프 채널(`_graph`)의 씨앗 · 질의 · 홉 수."""
    doc_ids: Sequence[str]
    query: str
    hops: int


@dataclass(frozen=True)
class GraphBudget:
    """그래프 탐색량 예산(P0-1 · 계약 3). 홉 수뿐 아니라 방문 정점·간선·프런티어·시간을 함께 제한합니다."""
    max_hops: int  # 앞뒤 각각. 회사 설정 `search_tuning.graph.hops`
    max_visited_vertices: int = 64
    max_edges: int = 256
    frontier_limit: int = 32
    statement_timeout_ms: int = 2000


class GraphDoc(NamedTuple):
    """그래프가 가리키는 문서 가운데 볼 수 있는 것."""
    is_active: bool  # 현행 판이 있는지
    title: str
    dept_owner: str
    security_level: str
    allowed_depts: tuple[str, ...]


@dataclass(frozen=True)
class GraphItem:
    """문서 하나의 협업 그래프(옛 ontology_graph_meta 모양, 원천은 knowledge_assertion). 4차 회신 3번대로
    볼 수 없는 문서를 가리키는 항목은 뺌, is_active 는 현행 포인터로 다시 채움, 항목마다 source_doc_id."""
    source_doc_id: str
    meta: dict
