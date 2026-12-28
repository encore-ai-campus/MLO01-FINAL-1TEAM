"""`system_setting('search_tuning')` — 검색이 찾고 합치고 보여 주는 값. 다음 요청부터 반영됨.

원문: 후보와 결과 수는 ERD v2.1 584 · 598 · 610줄, RRF 상수와 1.0 인 비중은 검색 비교 설계 26줄과 02 아키텍처 v2.0 24줄, 넓히는 수와
씨앗 문서 수는 검색 · QA 통합설계 135 · 89줄. 1.0 이 아닌 비중은 비교 설계의 "×1.0" 과 다르다.
모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261227_10)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StrictInt

from rag_shared.policy.who import PolicyModel


def _count(low: int, high: int):
    return Annotated[StrictInt, Field(ge=low, le=high)]


def _off_or_enough(weight: float) -> float:
    if 0 < weight < 0.01:
        raise ValueError("must be 0 or at least 0.01")
    return weight


Weight = Annotated[float, Field(strict=True, ge=0.01, le=10)]
OptionalWeight = Annotated[float, Field(strict=True, ge=0, le=10), AfterValidator(_off_or_enough)]  # 0 이면 그 채널을 부르지도 합치지도 않음


class Candidates(PolicyModel):
    keyword: _count(5, 100)
    vector: _count(5, 100)
    results: _count(10, 100)  # 합친 뒤 남기는 조각. `answer_evidence.coverage.chunks` 보다 적으면 덮음 판정도 이만큼만 봄


class Fusion(PolicyModel):
    """RRF: 비중 / (`rrf_k` + 순위)의 합. `expansion` · `related_documents` 는 `hierarchical` 에서만 쓰임."""
    rrf_k: _count(1, 1000)
    keyword: Weight
    vector: Weight
    graph: OptionalWeight
    expansion: OptionalWeight  # 넓힌 낱말로 찾은 조각
    related_documents: OptionalWeight  # 맞은 용어의 대표 사규


class Expansion(PolicyModel):
    """질문에 맞은 용어의 동의어로 넓히기."""
    mode: Literal["off", "flat", "hierarchical"]  # flat 은 질문과 한 번에, hierarchical 은 따로 찾아 비중을 달리해 합침
    concepts: _count(1, 20)  # 넓히는 데 쓰는 용어 수. 개념 칩은 자르지 않음
    tokens: _count(1, 20)  # 더하는 낱말 수. 위 끝은 원문의 값. 존재 안내의 제목 맞추기에는 `off` 여도 쓰임


class Graph(PolicyModel):
    seed_documents: _count(1, 10)  # 절차 질문에서 앞뒤 단계를 볼 상위 문서 수
    hops: _count(1, 5)  # 앞뒤 단계 수. 원문 보기의 흐름도와 답변의 충돌 카드도 같은 값


class Display(PolicyModel):
    """화면에 보이는 수. 0 이면 보이지 않음."""
    snippet_chars: _count(50, 1000)  # 문서 · 법령 · 이전 자료의 발췌
    snippets_per_document: _count(1, 5)
    references: _count(0, 20)  # 표준 양식과 외부 참고 사례(따로 셈)
    related_laws: _count(0, 10)
    hidden_notices: _count(0, 10)  # 존재 안내


class SearchTuning(PolicyModel):
    candidates: Candidates
    fusion: Fusion
    expansion: Expansion
    graph: Graph
    display: Display
    # 찾기 하나(이전 자료도)가 적어도 걸리는 시간: 못 보는 문서의 낱말이 걸린 시간으로 드러나지 않게. 색인을 점수 차례로 읽으며 못 보는 조각을 건너뛰어,
    # 못 보는 문서에만 있는 흔한 낱말 30개 넘게를 넣은 질문은 조각 37,677개에서 230 ~ 298ms 가 걸리고 조각 수에 비례해 늚. 이 값을 넘은 찾기는 가리지 못해
    # 지표 `rag_search_over_min_total` 로 셈. 위 끝은 응답 p95 1초(00 기획서 136줄)
    min_ms: _count(300, 1000)


DEFAULT_SEARCH_TUNING = SearchTuning(
    candidates=Candidates(keyword=30, vector=30, results=15),
    fusion=Fusion(rrf_k=60, keyword=1.0, vector=1.0, graph=1.0, expansion=0.4, related_documents=0.25),
    expansion=Expansion(mode="flat", concepts=5, tokens=20),  # 켬: 검색 비교 설계 26줄 "ON (expansion_limit=5)", 검색 · QA 통합설계 37 · 135줄 "상시 ON"
    graph=Graph(seed_documents=3, hops=5),
    display=Display(snippet_chars=200, snippets_per_document=2, references=5, related_laws=3, hidden_notices=3),
    min_ms=500)
