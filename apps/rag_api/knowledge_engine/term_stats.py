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


_current: TermStats | None = None


def current() -> TermStats:
    if _current is None:
        raise RuntimeError("검색 통계를 아직 올리지 않았습니다")
    return _current


async def refresh(keyword_index, today: date | None = None) -> None:
    """현행 청크 전체의 통계를 키워드 포트로 다시 읽음. "오늘"(한국 날짜)은 갱신할 때마다 새로 셈."""
    global _current
    _current = await keyword_index.term_stats(today or today_kst())
