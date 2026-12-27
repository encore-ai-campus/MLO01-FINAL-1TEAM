"""법령 조각의 순위(RRF)와 "관련 법령(참고)" 고르기. 법령은 공개 자료라 열람 조건이 없음."""
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from fractions import Fraction

from rag_api.knowledge_engine.ports import LawRow
from rag_api.knowledge_engine.types import RelatedLaw
from rag_shared.laws import OLD_PART
from rag_shared.policy_settings.search_tuning import SearchTuning

LAW_TOP_K = 15  # 법령 채널마다 상위 15(04 v2.1 4.3 4번). 화면에는 `display.related_laws` 로 나타나 회사 설정이 아님
# 처음 배포한 팩은 법령 하나를 여러 줄로 나눠 doc_code 끝에 -Pnn, 제목 끝에 " (n/m)" 이 붙음(735행 = 188 법령)
LAW_PART, TITLE_PART = re.compile(OLD_PART), re.compile(r" \(\d+/\d+\)$")


@dataclass(frozen=True)
class LawQuery:
    """조문 찾기 한 번."""
    text: str
    pack: str
    on: date  # 이날 시행 중인 판
    k: int  # 채널마다 찾는 조각 수
    similarity_min: float
    rrf_k: int


def rank_laws(keyword_rows: Sequence[LawRow], vector_rows: Sequence[LawRow] | None, k: int, min_cosine: float) -> list[LawRow]:
    """법령 조각을 RRF(가중치 없이 1/(k+순위) 합) 순으로.
    노출 하한(18차 회신 2절 2): 벡터 채널에서 코사인(1 - 거리)이 `min_cosine` 이상인 조각이 하나라도 있는 법령만. 임베딩이 없어
    벡터 채널을 못 돌면(`vector_rows` None) 키워드 일치 점수(bm25) > 0 인 법령만. 넘는 법령이 없으면 빈 목록. 순서는 RRF 그대로."""
    if vector_rows is None:
        shown = {LAW_PART.sub("", r.doc_code) for r in keyword_rows if (r.bm25 or 0) > 0}
        vector_rows = []
    else:  # 근거 부족 판정의 코사인과 같은 계산(1 - 거리, 기준보다 작으면 뺌)
        shown = {LAW_PART.sub("", r.doc_code) for r in vector_rows
                 if r.distance is not None and not 1 - r.distance < min_cosine}
    score: dict[str, Fraction] = {}  # 정확히 견줌(`engine.fuse` 와 같음)
    rows: dict[str, LawRow] = {}
    for ranked in (keyword_rows, vector_rows):
        for rank, r in enumerate(ranked, 1):
            score[r.chunk_id] = score.get(r.chunk_id, 0) + Fraction(1, k + rank)
            rows[r.chunk_id] = r
    ranked = sorted(score, key=lambda c: (-score[c], c))  # 동점은 조각 ID
    return [rows[cid] for cid in ranked if LAW_PART.sub("", rows[cid].doc_code) in shown]


def fuse_laws(keyword_rows: Sequence[LawRow], vector_rows: Sequence[LawRow] | None, tuning: SearchTuning,
              min_cosine: float) -> list[RelatedLaw]:
    """법령마다 가장 높은 조각 하나, 앞 `display.related_laws` 건.
    법령은 doc_code 끝 -Pnn 을 뗀 값으로 묶음(나눈 파일이 여러 칸을 차지하지 않게, 백엔드 결정). 응답 doc_code 는 맞은 부분 값 그대로,
    제목은 끝 " (n/m)" 만 뗌(머리표 [법령 원문]·[행정규칙·고시] 는 둠)."""
    best: dict[str, LawRow] = {}
    for row in rank_laws(keyword_rows, vector_rows, tuning.fusion.rrf_k, min_cosine):
        best.setdefault(LAW_PART.sub("", row.doc_code), row)
    show = tuning.display
    return [RelatedLaw(r.doc_code, TITLE_PART.sub("", r.title), r.law_version, r.section_path, r.content[:show.snippet_chars], r.effective_from)
            for r in list(best.values())[:show.related_laws]]
