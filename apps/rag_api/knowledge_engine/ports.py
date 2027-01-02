"""검색 포트(Protocol)와 어댑터 결과·예외 형(검색 포트·어댑터 구현 계획 3.1절).

저장소를 바꿀 때 이 인터페이스 뒤의 어댑터만 갈아 끼웁니다.
열람 판정은 `acl.py` 가 계산해 `AccessFilter` 로 넘기고 어댑터는 번역만 합니다.
"""
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, Protocol
from uuid import UUID

RelationType = Literal["precedes", "requiresForm", "conflictsWith"]
Direction = Literal["out", "in"]

from rag_api.contracts.search import ArchiveSearchRequest, ArchiveSearchResponse
from rag_api.knowledge_engine.acl import AccessFilter
from rag_api.knowledge_engine.term_stats import TermStats
from rag_shared.policy.document_view import Reader
from rag_shared.policy_settings.search_tuning import SearchTuning


class IndexUnavailable(Exception):
    """검색 색인 어댑터의 일시 장애(연결 끊김 · 표/색인 부재 · 네트워크 오류 등)."""


@dataclass(frozen=True)
class KeywordHit:
    """키워드 채널 후보. `representative` 는 토큰이 하나도 안 맞으면 `bm25=None`."""
    chunk_id: str
    doc_id: str
    bm25: float | None


@dataclass(frozen=True)
class VectorHit:
    """벡터 채널 후보. `distance` 는 코사인 거리 원값(작을수록 가까움)."""
    chunk_id: str
    doc_id: str
    distance: float


@dataclass(frozen=True)
class LawRow:
    """법령 채널 결과(공개 자료라 채운 행 그대로). 키워드는 `bm25`, 벡터는 `distance` 를 채움."""
    chunk_id: str
    doc_code: str
    title: str
    law_version: str
    section_path: str
    content: str
    effective_from: date
    bm25: float | None = None
    distance: float | None = None


@dataclass(frozen=True)
class GraphEdge:
    """승인·활성 절차/서식/충돌 명제. `assertion_id` 로 PG 원본 `knowledge_assertion` 을 직접 검증합니다(P0-3)."""
    relation_type: str
    subject_key: str
    object_key: str
    cond: str | None
    source_doc_id: str
    evidence_version_id: UUID | None
    assertion_id: UUID | None = None


class KeywordIndex(Protocol):
    async def search(self, flt: AccessFilter, query: str, k: int) -> list[KeywordHit]: ...
    async def representative(self, flt: AccessFilter, doc_ids: list[str], query: str) -> list[KeywordHit]: ...
    async def term_stats(self, today: date) -> TermStats: ...


class VectorIndex(Protocol):
    async def search(self, flt: AccessFilter, vector: list[float], k: int) -> list[VectorHit]: ...


class LawIndex(Protocol):
    async def keyword(self, today: date, query: str, k: int, *, numbered: bool = False) -> list[LawRow]: ...
    async def vector(self, today: date, vector: list[float], k: int, *, numbered: bool = False) -> list[LawRow]: ...


class GraphStore(Protocol):
    async def step_edges(
        self,
        flt: AccessFilter,
        frontier: Sequence[str],
        *,
        relation_type: RelationType,
        direction: Direction,
        limit: int,
    ) -> list[GraphEdge]: ...


@dataclass(frozen=True)
class ArchiveQuery:
    """이전 자료 검색 한 번(`ArchiveSearch.search`)."""
    body: ArchiveSearchRequest
    trace_id: str
    tuning: SearchTuning = field(kw_only=True)
    today: date | None = None


class ArchiveSearch(Protocol):
    async def search(self, query: ArchiveQuery, who: Reader) -> ArchiveSearchResponse: ...


@dataclass(frozen=True)
class EmbedEgress:
    """원격 임베딩 전송 확인과 감사에 넘기는 맥락."""
    pack: str | None = None
    trace_id: str | None = None
    question_text: str | None = None
    note: Callable[[str], None] | None = None


class Embedder(Protocol):
    def embed_query(self, text: str, *, pack: str | None = None, egress: EmbedEgress | None = None) -> list[float]: ...
