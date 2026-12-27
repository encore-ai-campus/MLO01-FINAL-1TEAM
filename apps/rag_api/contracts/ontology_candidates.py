"""사전 후보 검수(승인 · 반려) 요청 · 응답 모델(정책 설정화 계획 2.1). 후보의 꼴은 `rag_shared/concept_candidates.py`."""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import OptionalReason, RequiredReason
from rag_api.contracts.ontology import Concept
from rag_shared.request_limits import page_size

CandidateStatus = Literal["pending", "approved", "rejected"]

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
