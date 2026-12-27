"""제 화면이 없는 할 일(`/admin/v1/review-tasks/{task_id}*`)의 요청과 응답."""
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from rag_api.knowledge.contracts import NoteRequest


class RecommendedConcept(BaseModel):
    concept_id: str
    canonical_term: str


class Recommendation(BaseModel):
    """이 문서를 열어 주면 좋을 부서."""
    dept_code: str
    dept_name: str
    concepts: list[RecommendedConcept] = Field(description="문서와 맞은 핵심 용어. 요청자가 볼 수 있는 것만")


class LawChange(BaseModel):
    """이 문서가 가리키는 법이 바뀌는 것."""
    law_id: str
    title: str
    effective_from: date = Field(description="바뀐 글의 시행일. 폐지면 법이 없어지는 첫날")
    ended: bool
    articles: list[str] = Field(description="문서가 적은 조문 가운데 앞 판과 달라진 것. 법 이름만 적은 문서면 달라진 조문 모두, 폐지면 빔")
    source_url: str


class ReviewTaskResponse(BaseModel):
    task_id: UUID
    kind: str  # `review_task.task_type`
    status: str
    reason: str
    doc_id: str
    title: str
    dept_owner: str
    dept_name: str
    created_at: datetime
    recommendation: Recommendation | None = None  # `dept_recommend` 만
    law_change: LawChange | None = None  # `law_impact` 만
    trace_id: str


class TaskDecisionRequest(NoteRequest):
    decision: Literal["approve", "reject"]


class TaskDecisionResponse(BaseModel):
    task_id: UUID
    status: Literal["approved", "rejected"]
    warnings: list[str] = []
    audit_log_id: UUID | None = None  # 문서의 열람 부서를 바꿨을 때만
    trace_id: str
