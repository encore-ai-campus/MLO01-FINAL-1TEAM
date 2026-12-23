"""부서 관리자의 사전 변경 요청 모델(정책 설정화 계획 2.2).

새 개념은 용어 사전 추가 본문에서 소관(`dept_owner`, 서버가 요청자 주 부서로 정함, 계획 1.2 "자기 부서 몫만")과 관련 문서
(`related_doc_ids`, 승인 뒤 관리자가 사전 수정으로 붙임)를 뺀 것, 수정은 사전 후보 검수의 `CandidateUpdate`(표기 · 동의어 · 설명,
경계 계약 `dict_candidate`). 고를 개념에는 문서 ID 를 담지 않음.
"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic.json_schema import SkipJsonSchema

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import RequiredReason
from rag_api.contracts.ontology import ConceptCreateRequest
from rag_api.contracts.ontology_candidates import CANDIDATE_LIMIT_DEFAULT, CANDIDATE_LIMIT_MAX, Candidate, CandidateUpdate

ConceptId = Annotated[PgText, Field(min_length=1, max_length=64)]
# related_doc_ids 는 스키마에서 숨기고 받기만 해서 서비스가 error.field 를 붙인 422 로 거절(모르는 필드 422 에는 field 가 없음)
CreateValues = create_model("CreateValues", __config__=ConfigDict(extra="forbid"), **{
    name: (f.annotation, f) for name, f in ConceptCreateRequest.model_fields.items() if name != "dept_owner"} | {
    "related_doc_ids": (SkipJsonSchema[list[str] | None], None)})


class CreateChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["create"]
    values: CreateValues
    reason: RequiredReason


class UpdateChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["update"]
    concept_id: ConceptId
    values: CandidateUpdate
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
    cursor: PgText | None = None

    def page(self) -> str:
        """커서의 목록: 사전 후보 목록의 커서는 422."""
        return "mine"


class MineResponse(BaseModel):
    requests: list[Candidate]
    next_cursor: str | None
    trace_id: str


class RequestableConcept(BaseModel):
    """고를 개념. 관련 문서 · 출처 문서 ID 는 담지 않음(사전 숨김은 관리자 기준이라 요청자가 못 보는 다른 부서 B급 ID 가 있음)."""
    concept_id: str
    canonical_term: str
    synonyms: list[str]
    description: str
    term_type: str
    dept_owner: str
    knowledge_pack: str
    security_level: str
    allowed_depts: list[str]


class RequestableConceptList(BaseModel):
    concepts: list[RequestableConcept]
    trace_id: str
