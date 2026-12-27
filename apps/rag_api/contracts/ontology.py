"""용어 사전 관리 API 요청 · 응답 모델과 입력 정리(ontology_concepts.md 2 · 3절, 9경로 계획 C절).

모양(타입 · 값 목록 · 모르는 필드)은 pydantic 이 막고, 글자 정리(앞뒤 공백 · NFC · 제어 문자 · 길이 · ID 모양)는 `cleaned` 가
`error.field` 를 붙인 422 로 막습니다(명세 3.2 "입력 검사"). PATCH 모델의 필드는 기본값이 None 이지만 타입은 None 을 받지 않아
`null` 을 보내면 422(`dept_owner` 를 비울 수 없음, 명세 3.2 4번).
"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import OptionalReason
from rag_shared.concept_input import ConceptLevel, Pack
from rag_shared.policy_settings.ontology_policy import TermType  # DB CHECK 계약 값, 설정 검증과 한 곳
from rag_shared.request_limits import MaxChars

ConceptStatus = Literal["candidate", "approved", "revoked"]


# --- 요청 -----------------------------------------------------------------------------------------------------


class ConceptListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: ConceptStatus | None = None
    knowledge_pack: Pack | None = None
    q: Annotated[PgText, MaxChars("concept_query_max_chars")] | None = None


class ConceptUpdateRequest(BaseModel):
    """보낸 필드만 바꿈(`model_dump(exclude_unset=True)`). 그 밖의 필드는 422(명세 3.3)."""
    model_config = ConfigDict(extra="forbid")
    canonical_term: str = None
    description: str = None
    synonyms: list[str] = None
    term_type: TermType = None
    dept_owner: str = None
    related_doc_ids: list[str] = None
    knowledge_pack: Pack = None
    security_level: ConceptLevel = None
    allowed_depts: list[str] = None


class ConceptRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: OptionalReason = None


# --- 응답 -----------------------------------------------------------------------------------------------------


class Concept(BaseModel):
    concept_id: str
    canonical_term: str
    synonyms: list[str]
    description: str
    term_type: str
    dept_owner: str
    related_doc_ids: list[str]  # 요청자가 못 보는 A급 문서 ID 는 뺌(22차 회신)
    restricted_doc_ids: list[str] = []  # 그 가운데 있는 것은 알지만 열 수 없는 문서: 화면은 번호와 "열람 제한"만 보임(22차 82줄)
    knowledge_pack: str
    security_level: str
    allowed_depts: list[str]
    status: str
    is_active: bool
    source_type: str
    source_doc_id: str | None
    dict_version: str


class ConceptListResponse(BaseModel):
    concepts: list[Concept]
    trace_id: str


class ConceptResponse(Concept):
    warnings: list[str] = Field(default_factory=list)
    trace_id: str
