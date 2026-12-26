"""`system_setting('answer_evidence')` — 근거가 충분한지의 기준값(경계 계약 3.6). 다음 질문부터 반영됨.

기본값은 02 아키텍처 v2.0 28줄(0건 또는 낱말 덮음 < 0.40 또는 벡터 1위 유사도 < 0.21)과 QA 기준서 27줄(근거 최대 5개).
세 조건은 늘 보고 회사는 기준값만 바꾼다. 결과 0건이면 어떤 값에서도 답하지 않는다. 회사가 더하는 조건은 `checks` 에 적는다.
판정은 `rag_api/qa/evidence.py`. 조건을 새로 만들면 여기에 모델 하나, 거기에 함수 하나, DB CHECK 증분이 든다.
`coverage.procedure` 말고는 모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261227_08)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated, Literal

from pydantic import Field, StrictInt, model_validator

from rag_shared.policy.who import PolicyModel, check_unique

Ratio = Annotated[float, Field(strict=True, gt=0, le=1)]  # 0 이면 그 조건을 끈 것과 같아 받지 않음


class ProcedureCoverage(PolicyModel):
    """절차 질문은 조각 하나가 `coverage.min` 에 모자라도 이 둘을 넘으면 됨."""
    one: Ratio  # 가장 많이 담은 조각 하나가
    joined: Ratio  # 넘기는 근거를 모두 합쳐


class Coverage(PolicyModel):
    chunks: Annotated[StrictInt, Field(ge=1, le=20)]  # 찾은 조각 가운데 위에서 몇 개까지 볼지
    min: Ratio  # 그 가운데 하나가 담아야 하는 질문 낱말의 몫
    procedure: ProcedureCoverage | None = None  # 없으면 절차 질문도 다른 질문과 같음


class OfficialDocuments(PolicyModel):
    """근거에 공식 문서(`source_tier = 1`: 사규와 OJT 안내서)가 몇 건 이상."""
    piece: Literal["official_documents"]
    min: Annotated[StrictInt, Field(ge=1, le=5)]


class DistinctDocuments(PolicyModel):
    """근거가 서로 다른 문서 몇 건 이상."""
    piece: Literal["distinct_documents"]
    min: Annotated[StrictInt, Field(ge=2, le=5)]


Check = Annotated[OfficialDocuments | DistinctDocuments, Field(discriminator="piece")]


class AnswerEvidence(PolicyModel):
    evidence_chunks: Annotated[StrictInt, Field(ge=1, le=5)]  # AI 에 넘기는 근거 수
    similarity_min: Ratio  # 벡터 1위 유사도. 관련 법령과 조문 찾기의 하한도 같은 값(18차 회신 2절 2)
    followup_min: Ratio  # 이어 묻기에서 넘기는 근거가 담아야 하는 이번 질문의 새 낱말의 몫
    coverage: Coverage
    checks: tuple[Check, ...]  # AI 에 넘기기 전과 응답에 싣기 전에 한 번씩 봄

    @model_validator(mode="after")
    def check_checks(self):
        check_unique(tuple(c.piece for c in self.checks), "checks")
        if any(c.min > self.evidence_chunks for c in self.checks):  # 넘기는 조각보다 많은 문서는 있을 수 없어 늘 답하지 않게 됨
            raise ValueError("checks must not ask for more documents than evidence_chunks")
        return self


DEFAULT_ANSWER_EVIDENCE = AnswerEvidence(evidence_chunks=5, similarity_min=0.21, followup_min=0.25, coverage=Coverage(chunks=10, min=0.40), checks=())
