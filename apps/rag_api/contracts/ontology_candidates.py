"""사전 후보 검수(승인 · 반려) 요청 · 응답 모델과 후보 내용 꼴(정책 설정화 계획 2.1, 경계 계약 1.3 `review_task` 행).

후보는 `review_task`(`pending`)의 `payload_json` 에만 있고 승인 때 `ontology_concept` 에 넣는다. 작업 종류는 새 개념
`ontology_candidate`, 있는 개념의 표기 · 동의어 · 설명 · 회수 `dict_candidate`. LLM 후보는 `target_type = 'concept'`,
사람 요청은 `'concept_request'`(야간 500건 셈에서 뺌). 같은 대상 대기 하나(`uq_review_task_pending`)의 대상 ID 는
새 개념이면 `candidate_key(대표어, B급이면 부서)`, 있는 개념이면 `concept_id`.
"""
import unicodedata
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import OptionalReason, RequiredReason
from rag_api.contracts.ontology import Concept
from rag_shared.request_limits import page_size
from rag_shared.term_overlap import term_key

TASK_TYPES = ("ontology_candidate", "dict_candidate")  # review_task.task_type CHECK(계약 값)
CONCEPT_TASK = "dict_candidate"  # 대상 ID 가 concept_id 인 작업 종류
Op = Literal["create", "update", "revoke"]
Origin = Literal["llm", "dept_manager"]
SOURCE_TYPES: dict[str, str] = {"llm": "llm_approved", "dept_manager": "manual"}  # 계획 2.1 승인 규칙 4
CandidateStatus = Literal["pending", "approved", "rejected"]


def candidate_key(term: str, dept: str | None = None) -> str:
    """새 개념 후보의 같은 대상 열쇠: 표기 충돌 열쇠 `term_key`(공백 · 대소문자 무시)와 같은 규칙 + NFC. 부서 한정(B)이면 앞에 그 부서와
    빈칸(표기 열쇠에는 빈칸이 없어 겹치지 않음): 부서가 다르면 같은 표기를 따로 둘 수 있음(18차 회신 47 · 48줄)."""
    key = term_key(unicodedata.normalize("NFC", term))
    return (key if dept is None else f"{dept} {key}")[:128]  # shortcut: `target_id VARCHAR(128)` 를 넘는 긴 표기는 앞이 같으면 같은 대상으로 봄, 긴 용어를 받게 되면 열을 넓힘


class CandidateUpdate(BaseModel):
    """수정 후보 값(`dict_candidate` 의 update): 경계 계약대로 표기 · 동의어 · 설명만, 보낸 필드만 바꿈. 그 밖 필드 · 빈 값은
    부서 관리자 제출 422 · 승인 409(`CANDIDATE_INVALID`). 열람 값 · 관련 문서 · 소관 · 팩은 용어 사전 관리에서만."""
    model_config = ConfigDict(extra="forbid")
    canonical_term: str = None
    synonyms: list[str] = None
    description: str = None

    @model_validator(mode="after")
    def check_not_empty(self):
        if not self.model_fields_set:
            raise ValueError("바꿀 값이 없음")
        return self


class CandidateScope(BaseModel):
    """요청 때 열람 범위: 개념의 상태(아직 없는 새 개념은 null) · 등급 · 열람 부서, 출처 문서와 그 등급 · 열람 부서 · 종류(출처가 없으면 null).
    후보 목록은 지금 값과 이 값을 둘 다 볼 수 있는 사람에게만 보임(그때 뽑은 글이 넓어진 뒤 드러나지 않게).
    부서는 정렬해 담음(순서만 다르면 같음). update · revoke 는 승인 때 잠근 행으로 다시 만든 값과 다르면 409. 출처 문서 ID 가 있어 응답에 내지 않음."""
    model_config = ConfigDict(extra="forbid", strict=True)
    status: str | None
    security_level: str
    allowed_depts: list[str]
    source_doc_id: str | None
    source_security_level: str | None
    source_allowed_depts: list[str] | None
    source_doc_type: str | None = None


class CandidatePayload(BaseModel):
    """`payload_json` 꼴. 승인 코드는 `op` 만 보고 `origin` 으로 갈라지지 않는다(출처 종류 `SOURCE_TYPES` 만 씀).
    검사 때 `context={"task_type": 행의 작업 종류}` 를 넘김: create ⇔ `ontology_candidate`, update · revoke ⇔ `dict_candidate`."""
    model_config = ConfigDict(extra="ignore")
    op: Op
    origin: Origin
    requested_by: UUID | None = None  # 사람 요청의 요청자(LLM 후보는 없음)
    values: dict[str, Any] = {}  # 바꿀 값: create 는 개념 추가 본문, update 는 CandidateUpdate
    before: dict[str, Any] | None = None  # update · revoke 의 요청 때 개념 값(다르면 승인 409), 비지 않음
    source_doc_id: str | None = None  # LLM 후보의 출처 문서(create 는 승인 때 이 문서의 지금 열람 값을 씀)
    scope: CandidateScope | None = Field(default=None, exclude=True)  # 사람의 create 만 없음(적어 낸 `values` 가 그때 값), 응답에 내지 않음

    @model_validator(mode="after")
    def check_shape(self, info: ValidationInfo):
        task_type = (info.context or {}).get("task_type")
        on_concept = self.op != "create"
        if task_type not in TASK_TYPES or on_concept != (task_type == CONCEPT_TASK):
            raise ValueError("작업 종류와 op 짝이 맞지 않음")
        if on_concept != (self.before is not None) or self.before == {}:
            raise ValueError("before 는 update · revoke 에만, 비지 않게")
        if (on_concept or self.origin == "llm") != (self.scope is not None):
            raise ValueError("scope 는 update · revoke 와 LLM 후보에 꼭, 사람의 create 에는 없음")
        return self


CandidateLimit = page_size("concept_candidate_limit")


class CandidateListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: CandidateStatus = "pending"
    limit: CandidateLimit
    cursor: PgText | None = None

    def page(self) -> str:
        """커서의 목록 · 거름: 다른 status 나 내 요청의 커서는 422."""
        return f"candidates.{self.status}"


class CandidateApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: OptionalReason = None


class CandidateRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: RequiredReason


class Candidate(BaseModel):
    task_id: UUID
    task_type: str
    target_type: str
    target_id: str
    target_dept_owner: str | None
    reason: str | None
    payload: dict[str, Any]
    status: str
    decided_by: UUID | None
    decision_note: str | None
    decided_at: datetime | None
    created_at: datetime


class CandidateListResponse(BaseModel):
    candidates: list[Candidate]
    next_cursor: str | None
    trace_id: str


class CandidateResponse(Candidate):
    warnings: list[str] = Field(default_factory=list)
    trace_id: str


class CandidateApproveResponse(CandidateResponse):
    concept: Concept
