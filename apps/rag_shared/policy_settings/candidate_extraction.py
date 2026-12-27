"""`system_setting('candidate_extraction')` — 밤마다 회사가 올린 문서에서 사전 후보를 LLM 으로 뽑을지, 얼마나 뽑을지. 다음 밤부터 반영됨.

모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261230_01)와 판정이 같고 통합 시험이 견준다.
"""
from typing import Annotated

from pydantic import Field, StrictBool, StrictInt

from rag_shared.policy.who import PolicyModel


class CandidateExtractionPolicy(PolicyModel):
    enabled: StrictBool
    open_limit: Annotated[StrictInt, Field(ge=1, le=100_000)]  # 대기 중인 검토 할 일이 이만큼이면 멈춤(04 ERD v2.5 464줄 "500건")
    docs_per_night: Annotated[StrictInt, Field(ge=1, le=1000)]
    retry_days: Annotated[StrictInt, Field(ge=0, le=3650)]  # 반려한 후보를 다시 내지 않는 날


DEFAULT_CANDIDATE_EXTRACTION = CandidateExtractionPolicy(enabled=True, open_limit=500, docs_per_night=50, retry_days=90)
