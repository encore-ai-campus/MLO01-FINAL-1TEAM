"""검색 통계(계획 3.7): 현행 청크 전체의 토큰별 청크 빈도(df)와 청크 수(N). 근거 부족 판정(qa)의 IDF 덮음에 씁니다.

`refresh` 를 앱 시작 때와 TERM_STATS_REFRESH_S 마다 부릅니다(main 의 갱신 작업).
"""
import math
from dataclasses import dataclass
from datetime import date

from rag_shared.current_version import today_kst


@dataclass(frozen=True)
class TermStats:
    n: int
    df: dict[str, int]

    def idf(self, token: str) -> float:
        """ln(1 + (N − df + 0.5) / (df + 0.5)). 말뭉치에 없는 토큰(df 0)이 가장 큼."""
        df = self.df.get(token, 0)
        return math.log(1 + (self.n - df + 0.5) / (df + 0.5))

    def coverage(self, query_tokens: list[str], lexemes: list[str]) -> float | None:
        """질의 토큰(중복 없이) IDF 합 중 청크 lexemes 가 가진 몫. 질의 토큰이 없으면 None."""
        q = set(query_tokens)
        if not q:
            return None
        have = set(lexemes)
        return sum(self.idf(t) for t in q if t in have) / sum(self.idf(t) for t in q)


def top_coverage_chunks(chunks, tokens: list[str], stats: TermStats) -> float | None:
    """주어진 청크 목록의 개별 IDF 덮음 중 최댓값. 질의 토큰이나 청크가 없으면 None."""
    if not tokens or not chunks:
        return None
    return max((stats.coverage(tokens, c.lexemes) or 0.0 for c in chunks), default=None)


def evidence_union_coverage(chunks, tokens: list[str], stats: TermStats) -> float | None:
    """주어진 청크 목록 전체 lexemes 합집합의 질의 토큰 IDF 덮음. 질의 토큰이나 청크가 없으면 None."""
    if not tokens or not chunks:
        return None
    union_lexemes = list({lx for c in chunks for lx in c.lexemes})
    return stats.coverage(tokens, union_lexemes)


def top_coverage(result, tokens: list[str], stats: TermStats, top_n: int) -> float | None:
    """후보 상위 `top_n` 청크의 IDF 덮음 중 최댓값. 질의 토큰이 없으면 None."""
    return top_coverage_chunks(result.chunks[:top_n], tokens, stats)


def insufficient(result, tokens: list[str], stats: TermStats, cfg, *, multi_hop: bool = False, note: dict | None = None) -> bool:
    """근거 부족(R3, A46, qa 계획 3.3 · Track ① P1-A). qa 와 평가 스크립트가 같이 씀.
    - legacy: 상위 insufficient_coverage_chunks(10) 청크 개별 덮음 최댓값 < 0.40 또는 벡터 1위 코사인 < 0.21.
    - evidence_set: LLM 투입 상위 qa_evidence_chunks(5) 청크 기준.
      single_max >= 0.40 이면 통과; 미만 시 Single-hop(multi_hop=False)은 즉시 불충분(FAR 방어),
      Multi-hop(multi_hop=True, graph_hybrid)에 한해 single_max >= r3_evidence_single_min AND
      union_cov >= r3_evidence_union_min 이면 합집합 구제 통과.
    임베딩 장애면 코사인이 없어 덮음만, 질의 토큰이 없으면 덮음이 없어 코사인만 봄(P0-4).
    `tokens` 는 원래 질문의 tokenize_ko(확장 토큰 아님).
    `note` 를 주면 본 조각의 값과 기준을 적음(답변 기록). 판정은 같고, 보지 않고 끝난 조각은 적지 않음."""
    seen = {} if note is None else note
    values, mins = seen.setdefault("values", {}), seen.setdefault("mins", {})

    def under(piece: str, value: float | None, least: float) -> bool:
        """값이 있고 기준보다 작은지. 본 값을 적음."""
        values[piece], mins[piece] = value, least
        return value is not None and value < least

    mode = getattr(cfg, "r3_mode", "legacy")
    if mode != "evidence_set":
        values["chunks"] = cfg.insufficient_coverage_chunks
        if not result.chunks:
            return True
        thin = under("coverage", top_coverage(result, tokens, stats, cfg.insufficient_coverage_chunks), cfg.insufficient_coverage_min)
        far = under("cosine", result.vector_top1_cosine, cfg.insufficient_cosine_min)
        return thin or far

    values["chunks"] = cfg.qa_evidence_chunks
    selected = result.chunks[: cfg.qa_evidence_chunks]
    if not selected or under("cosine", result.vector_top1_cosine, cfg.insufficient_cosine_min):
        return True
    if not tokens:
        return False
    single_max = top_coverage_chunks(selected, tokens, stats)
    thin = under("coverage", single_max, cfg.insufficient_coverage_min)
    if single_max is None or not thin:
        return single_max is None
    if not multi_hop:
        return True
    union_cov = evidence_union_coverage(selected, tokens, stats)
    too_little = under("union", union_cov, cfg.r3_evidence_union_min)
    return under("single", single_max, cfg.r3_evidence_single_min) or union_cov is None or too_little


_current: TermStats | None = None


def current() -> TermStats:
    if _current is None:
        raise RuntimeError("검색 통계를 아직 올리지 않았습니다")
    return _current


async def refresh(keyword_index, today: date | None = None) -> None:
    """현행 청크 전체의 통계를 키워드 포트로 다시 읽음. "오늘"(한국 날짜)은 갱신할 때마다 새로 셈."""
    global _current
    _current = await keyword_index.term_stats(today or today_kst())
