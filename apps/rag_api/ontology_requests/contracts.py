"""부서 관리자의 사전 변경 요청 모델(정책 설정화 계획 2.2). 바꿀 값은 용어 사전 관리의 추가 · 수정 본문 그대로."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import RequiredReason
from rag_api.contracts.ontology import ConceptCreateRequest, ConceptUpdateRequest
from rag_api.contracts.ontology_candidates import CANDIDATE_LIMIT_DEFAULT, CANDIDATE_LIMIT_MAX, Candidate

ConceptId = Annotated[PgText, Field(min_length=1, max_length=64)]


class CreateChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["create"]
    values: ConceptCreateRequest
    reason: RequiredReason


class UpdateChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["update"]
    concept_id: ConceptId
    values: ConceptUpdateRequest
    reason: RequiredReason


class RevokeChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["revoke"]
    concept_id: ConceptId
    reason: RequiredReason


ChangeRequest = Annotated[CreateChange | UpdateChange | RevokeChange, Field(discriminator="op")]


class MineQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=CANDIDATE_LIMIT_DEFAULT, ge=1, le=CANDIDATE_LIMIT_MAX)
    offset: int = Field(default=0, ge=0)


class MineResponse(BaseModel):
    requests: list[Candidate]
    trace_id: str
