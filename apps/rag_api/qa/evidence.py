"""근거가 충분한지의 판정(R3, 경계 계약 3.6). qa 와 평가 스크립트가 같이 씀. 판정마다 결과 · 본 값 · 기준을 한 값으로 돌려줌: 흐름은 결과만, 답변 기록은 모두 씀."""
from collections.abc import Collection
from dataclasses import dataclass

from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.term_stats import TermStats
from rag_api.knowledge_engine.types import RetrievalResult
from rag_api.shared.config import Config


@dataclass(frozen=True)
class Piece:
    piece: str
    value: float | None  # 볼 것이 없으면 None(임베딩 장애의 코사인, 토큰이 없는 질문의 덮음)
    min: float

    @property
    def short(self) -> bool:
        """값이 있고 기준보다 작은지."""
        return self.value is not None and self.value < self.min


@dataclass(frozen=True)
class Judged:
    lacking: bool
    chunks: int  # 덮음을 본 청크 수
    pieces: tuple[Piece, ...] = ()  # 본 차례대로


def judge(found: RetrievalResult, tokens: list[str], stats: TermStats, cfg: Config, *, multi_hop: bool = False, novel: Collection[str] = ()) -> Judged:
    """- legacy: 상위 insufficient_coverage_chunks(10) 청크 개별 덮음 최댓값 < 0.40 또는 벡터 1위 코사인 < 0.21.
    - evidence_set: LLM 투입 상위 qa_evidence_chunks(5) 청크 기준. single_max >= 0.40 이면 통과; 미만 시 Single-hop(multi_hop=False)은 즉시 불충분,
      Multi-hop(graph_hybrid)에 한해 single_max >= r3_evidence_single_min AND union_cov >= r3_evidence_union_min 이면 통과.
    `tokens` 는 원래 질문의 tokenize_ko(확장 토큰 아님). `novel` 은 이어 묻기에서 이번 질문에만 있는 낱말: 앞을 통과했으면 넘길 근거가 이것도 덮는지 봄."""
    judged = (_evidence_set if cfg.r3_mode == "evidence_set" else _legacy)(found, tokens, stats, cfg, multi_hop)
    if judged.lacking or not novel:
        return judged
    new = Piece("novel", term_stats.evidence_union_coverage(found.chunks[:cfg.qa_evidence_chunks], novel, stats), cfg.r3_evidence_single_min)
    return Judged(new.value <= 0.0 or new.short, judged.chunks, (*judged.pieces, new))


def _legacy(found: RetrievalResult, tokens: list[str], stats: TermStats, cfg: Config, _: bool) -> Judged:
    top = cfg.insufficient_coverage_chunks
    if not found.chunks:
        return Judged(True, top)
    pieces = (Piece("coverage", term_stats.top_coverage(found, tokens, stats, top), cfg.insufficient_coverage_min),
              Piece("cosine", found.vector_top1_cosine, cfg.insufficient_cosine_min))
    return Judged(any(p.short for p in pieces), top, pieces)


def _evidence_set(found: RetrievalResult, tokens: list[str], stats: TermStats, cfg: Config, multi_hop: bool) -> Judged:
    top, far = cfg.qa_evidence_chunks, Piece("cosine", found.vector_top1_cosine, cfg.insufficient_cosine_min)
    if not found.chunks:
        return Judged(True, top)
    if far.short or not tokens:
        return Judged(far.short, top, (far,))
    best = Piece("coverage", term_stats.top_coverage(found, tokens, stats, top), cfg.insufficient_coverage_min)
    if not (best.short and multi_hop):
        return Judged(best.short, top, (far, best))
    joined = (Piece("union", term_stats.evidence_union_coverage(found.chunks[:top], tokens, stats), cfg.r3_evidence_union_min),
              Piece("single", best.value, cfg.r3_evidence_single_min))
    return Judged(any(p.short for p in joined), top, (far, best, *joined))
