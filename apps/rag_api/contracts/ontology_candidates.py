"""사전 후보 검수(승인 · 반려) 요청 · 응답 모델과 후보 내용 꼴(정책 설정화 계획 2.1, 경계 계약 1.3 `review_task` 행).

후보는 `review_task`(`pending`)의 `payload_json` 에만 있고 승인 때 `ontology_concept` 에 넣는다. 작업 종류는 새 개념
`ontology_candidate`, 있는 개념의 표기 · 동의어 · 설명 · 회수 `dict_candidate`. LLM 후보는 `target_type = 'concept'`,
사람 요청은 `'concept_request'`(야간 500건 셈에서 뺌). 같은 대상 대기 하나(`uq_review_task_pending`)의 대상 ID 는
새 개념이면 `candidate_key(대표어)`, 있는 개념이면 `concept_id`.
"""
import unicodedata
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_api.contracts.documents_admin import OptionalReason, RequiredReason
from rag_api.contracts.ontology import Concept
from rag_shared.limit_settings import request_limit

# 옛 배포 YAML 에 없으면 None: 기동은 하고 이 상한을 쓰는 목록 경로만 503(admin_ontology_candidates)
CANDIDATE_LIMIT_DEFAULT = request_limit("concept_candidate_limit_default", required=False)
CANDIDATE_LIMIT_MAX = request_limit("concept_candidate_limit_max", required=False)
TASK_TYPES = ("ontology_candidate", "dict_candidate")  # review_task.task_type CHECK(계약 값)
CONCEPT_TASK = "dict_candidate"  # 대상 ID 가 concept_id 인 작업 종류
Op = Literal["create", "update", "revoke"]
Origin = Literal["llm", "dept_manager"]
SOURCE_TYPES: dict[str, str] = {"llm": "llm_approved", "dept_manager": "manual"}  # 계획 2.1 승인 규칙 4
CandidateStatus = Literal["pending", "approved", "rejected"]


def candidate_key(term: str) -> str:
    """새 개념 후보의 같은 대상 열쇠: NFC · 앞뒤 공백 · 대소문자(계획 2.1, `target_id VARCHAR(128)`)."""
    return unicodedata.normalize("NFC", term.strip()).casefold()[:128]


class CandidatePayload(BaseModel):
    """`payload_json` 꼴. 승인 코드는 `op` 만 보고 `origin` 으로 갈라지지 않는다(출처 종류 `SOURCE_TYPES` 만 씀)."""
    model_config = ConfigDict(extra="ignore")
    op: Op
    origin: Origin
    requested_by: UUID | None = None  # 사람 요청의 요청자(LLM 후보는 없음)
    values: dict[str, Any] = {}  # 바꿀 값: create 는 개념 추가 본문, update 는 수정 본문(보낸 필드만)
    before: dict[str, Any] | None = None  # update · revoke 의 요청 때 개념 값(다르면 승인 409)
    source_doc_id: str | None = None  # LLM 후보의 출처 문서(create 는 승인 때 이 문서의 지금 열람 값을 씀)

    @model_validator(mode="after")
    def check_before(self):
        if (self.op == "create") != (self.before is None):
            raise ValueError("before 는 update · revoke 에만 있음")
        return self


class CandidateListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: CandidateStatus = "pending"
    limit: int = Field(default=CANDIDATE_LIMIT_DEFAULT, ge=1, le=CANDIDATE_LIMIT_MAX)
    offset: int = Field(default=0, ge=0)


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
    trace_id: str


class CandidateResponse(Candidate):
    warnings: list[str] = Field(default_factory=list)
    trace_id: str


class CandidateApproveResponse(CandidateResponse):
    concept: Concept
