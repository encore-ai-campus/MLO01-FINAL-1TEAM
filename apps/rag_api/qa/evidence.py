"""근거가 충분한지의 판정(R3, 경계 계약 3.6). qa 와 평가 스크립트가 같이 씀. 기준값은 회사 설정 `answer_evidence`.

판정마다 결과 · 본 값 · 기준을 한 값으로 돌려줌: 흐름은 결과만, 답변 기록은 모두 씀.
"""
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass

from rag_api.knowledge_engine import term_stats
from rag_api.knowledge_engine.term_stats import TermStats
from rag_api.knowledge_engine.types import DocMeta, RetrievalResult
from rag_shared.policy_settings.answer_evidence import AnswerEvidence


@dataclass(frozen=True)
class Piece:
    piece: str
    value: float | None  # 볼 것이 없으면 None(임베딩 장애의 코사인, 토큰이 없는 질문의 덮음)
    min: float

    @property
    def short(self) -> bool:
        """값이 있고 기준보다 작은지. 볼 것이 없는 값은 통과."""
        return self.value is not None and self.value < self.min


@dataclass(frozen=True)
class Judged:
    lacking: bool
    chunks: int  # 덮음을 본 청크 수
    pieces: tuple[Piece, ...] = ()  # 본 차례대로


# 회사가 더하는 조건(`answer_evidence.checks`)의 이름 → 서로 다른 문서들에서 세는 값
CHECKS: dict[str, Callable[[Collection[DocMeta]], int]] = {
    "official_documents": lambda docs: sum(d.source_tier == 1 for d in docs),
    "distinct_documents": len,
}


def check_documents(docs: Iterable[DocMeta], rule: AnswerEvidence, picked: int = 0) -> tuple[Piece, ...]:
    """회사가 더한 조건마다 센 값. 넘길 근거로 한 번(`judge`), 응답에 싣는 근거로 한 번 더 봄: 여럿을 넘겨도 하나만 인용할 수 있음.
    `picked` 는 질문이 고른 문서 수(고르지 않았으면 0): 고른 것보다 많은 문서는 요구하지 않음. 볼 수 없어 뺀 문서도 세고, 응답으로는 알리지 않음."""
    distinct = {d.doc_id: d for d in docs}.values()
    return tuple(Piece(c.piece, CHECKS[c.piece](distinct), min(c.min, picked or c.min)) for c in rule.checks)


def judge(found: RetrievalResult, tokens: list[str], stats: TermStats, rule: AnswerEvidence, *, procedure: bool = False,
          novel: Collection[str] = (), picked: int = 0) -> Judged:
    """0건이면 어떤 설정에서도 부족. `tokens` 는 이번 질문의 tokenize_ko(확장 토큰 아님), `procedure` 는 절차 질문인지.
    `novel` 은 이어 묻기에서 이번 질문에만 있는 낱말: 앞을 통과했으면 넘길 근거가 이것도 덮는지 봄. `picked` 는 `check_documents` 의 것."""
    cover, handed = rule.coverage, found.chunks[:rule.evidence_chunks]
    if not handed:
        return Judged(True, cover.chunks)
    best = Piece("coverage", term_stats.top_coverage(found, tokens, stats, cover.chunks), cover.min)
    far = Piece("cosine", found.vector_top1_cosine, rule.similarity_min)
    together = _together(handed, tokens, stats, best, rule) if procedure and best.short else ()
    thin = any(p.short for p in together) if together else best.short
    counted = check_documents((c.doc for c in handed), rule, picked)
    pieces, lacking = (best, far, *together, *counted), thin or any(p.short for p in (far, *counted))
    if novel and not lacking:
        new = Piece("novel", term_stats.evidence_union_coverage(handed, novel, stats), rule.followup_min)
        pieces, lacking = (*pieces, new), new.short
    return Judged(lacking, cover.chunks, pieces)


def _together(handed: list, tokens: list[str], stats: TermStats, best: Piece, rule: AnswerEvidence) -> tuple[Piece, ...]:
    """절차 질문에서 조각 하나로 모자랄 때 대신 보는 둘. 회사가 두지 않았으면 비어 있음."""
    least = rule.coverage.procedure
    if least is None:
        return ()
    return (Piece("union", term_stats.evidence_union_coverage(handed, tokens, stats), least.joined), Piece("single", best.value, least.one))
