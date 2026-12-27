"""관리자 신고 검수의 목록 필터 · 커서, 상세 · 처리 · Golden QA 후보 내보내기의 요청과 응답."""
from datetime import datetime
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from rag_api.contracts.common import PgText, csv_choices, page_cursor, page_key
from rag_api.contracts.documents_admin import StrictDate
from rag_api.contracts.feedback import Normalized
from rag_shared.request_limits import MaxChars, page_size

ReviewStatus = Literal["open", "in_review", "resolved", "dismissed"]
FeedbackType = Literal["like", "error_report", "revision_request"]
ReviewSort = Literal["newest", "oldest"]
DEFAULT_STATUS = "open,in_review"
DEFAULT_TYPES = "error_report,revision_request"
ExportFormat = Literal["json", "csv"]
EvidenceLabel = Literal["sufficient", "insufficient", "partial", "conflict"]  # 충분 · 부족 · 일부만 · 서로 어긋남


def review_cursor(sort: ReviewSort, created_at: datetime, feedback_id: UUID) -> str:
    return page_cursor(sort, created_at, feedback_id)


class ReviewListQuery(BaseModel):
    status: Annotated[PgText, csv_choices(get_args(ReviewStatus))] = Field(
        default=DEFAULT_STATUS, description="open, in_review, resolved, dismissed 중 쉼표로 구분한 목록")
    type: Annotated[PgText, csv_choices(get_args(FeedbackType))] | None = Field(
        default=None, description="like, error_report, revision_request 중 쉼표로 구분한 목록")
    sort: ReviewSort = "newest"
    limit: page_size("feedback_review_limit")
    cursor: PgText | None = None
    golden: bool = False
    restricted: bool = Field(default=False, description="true 면 볼 권한이 없어 답변이 가려진 검수자가 있을 수 있는 신고만(가려질 수 있는 등급이나 지난 판을 인용한 신고)")

    @field_validator("golden", "restricted", mode="before")
    @classmethod
    def check_flag(cls, value):
        if isinstance(value, str) and value not in ("true", "false"):
            raise ValueError("true 또는 false를 입력하세요.")
        return value

    def cursor_key(self) -> tuple[datetime, UUID] | None:
        return page_key(self.cursor, self.sort)


class ReviewReporter(BaseModel):
    user_id: UUID | None
    name: str | None
    dept_code: str | None


class ReviewCitation(BaseModel):
    chunk_id: str
    doc_id: str | None = None
    title: str | None = None
    dept_owner: str | None = None


class ReviewListItem(BaseModel):
    feedback_id: UUID
    created_at: datetime
    feedback_type: FeedbackType
    review_status: ReviewStatus
    reporter: ReviewReporter
    question: str
    comment: str | None
    cited: list[ReviewCitation]
    resolved_by: UUID | None
    resolved_at: datetime | None
    resolution_note: str | None
    is_golden_candidate: bool
    golden_candidate_at: datetime | None


class ReviewListResponse(BaseModel):
    feedback: list[ReviewListItem]
    next_cursor: str | None
    trace_id: str


class VisibleEvidence(BaseModel):
    """검수자가 지금 볼 수 있는 인용. 조각이 정리돼 판 원문에서도 못 찾으면 `section_path` · `text` 가 null."""
    chunk_id: str
    visible: Literal[True] = True
    doc_id: str
    doc_version: str
    is_current: bool
    section_path: str | None
    text: str | None


class DeptHiddenEvidence(BaseModel):
    """못 보는 B급: 확인을 넘길 소관 부서만."""
    model_config = ConfigDict(extra="forbid")
    chunk_id: str
    visible: Literal[False] = False
    dept_owner: str
    dept_name: str


class HiddenEvidence(BaseModel):
    """못 보는 A급 · 머리말 손상 · 계보를 확인하지 못한 인용."""
    model_config = ConfigDict(extra="forbid")
    chunk_id: str
    visible: Literal[False] = False


Evidence = VisibleEvidence | DeptHiddenEvidence | HiddenEvidence


class LabelCandidate(BaseModel):
    """답변이 고른 후보 가운데 검수자가 열 수 있는 조각. 글은 원문 보기로."""
    chunk_id: str
    doc_id: str
    title: str
    section_path: str | None


class FeedbackDetail(ReviewListItem):
    answer: str | None = Field(description="못 보는 A급 · 머리말 손상 · 계보 미확인 인용이 하나라도 있으면 null")
    can_finish: bool = Field(description="볼 권한이 없어 답변이 가려진 것이 아니면 true. false 면 이 신고를 끝낼 수 없음(검토 중 · 메모는 됨)")
    evidence: list[Evidence]
    answer_trace_id: str | None = Field(description="신고한 답변의 trace_id(감사 조회의 `trace_id` 로 찾음). 이어지지 않은 신고는 null")
    evidence_label: EvidenceLabel | None = Field(description="검수자가 본 근거: 충분 · 부족 · 일부만 · 서로 어긋남. 표시하지 않았으면 null")
    useful_chunk_ids: list[str] | None = Field(description="답이 있던 조각. 고르지 않았으면 null, 하나도 없으면 빈 목록. 검수자가 열 수 있는 것만")
    labeled_by: UUID | None
    labeled_at: datetime | None
    candidates: list[LabelCandidate] = Field(description="useful_chunk_ids 로 고를 수 있는 조각. 이어지지 않은 신고와 기록이 지워진 답변은 빈 목록")


class FeedbackDetailResponse(FeedbackDetail):
    trace_id: str


class FeedbackUpdateResponse(FeedbackDetail):
    warnings: list[Literal["WARN:PII_IN_REASON"]]
    trace_id: str


class FeedbackUpdateRequest(BaseModel):
    """보낸 필드만 바꿈. `resolution_note` 를 null 이나 빈 글로 보내면 메모를, `evidence_label` 을 null 로 보내면 표시를 지움."""
    model_config = ConfigDict(extra="forbid")
    review_status: ReviewStatus | None = None
    resolution_note: Annotated[PgText, MaxChars("feedback_comment_max_chars"), Normalized] | None = None
    is_golden_candidate: bool | None = None
    evidence_label: EvidenceLabel | None = Field(default=None, description="null 이면 표시를 지움(고른 조각도)")
    useful_chunk_ids: Annotated[list[Annotated[PgText, Field(min_length=1, max_length=128)]], Field(max_length=100)] | None = Field(
        default=None, description="상세의 candidates 가운데 답이 있던 조각. null 이면 고른 것을 지움")

    @model_validator(mode="after")
    def check_any(self):
        values = (self.review_status, self.is_golden_candidate)
        if all(value is None for value in values) and not self.model_fields_set & {"resolution_note", "evidence_label", "useful_chunk_ids"}:
            raise ValueError("review_status, resolution_note, is_golden_candidate, evidence_label, useful_chunk_ids 중 하나 이상을 보내세요.")
        return self


class GoldenCase(BaseModel):
    """Golden QA v2 문항 키(22차 2-1 · 2-2). 답변 · 코멘트 · 처리 메모 · 판 · 조각은 넣지 않음."""
    id: str = Field(description="GQA-FB-{feedback_id}")
    category: None = None
    mode: Literal["qa"] = "qa"
    actor_dept: str | None
    pack: str
    query: str
    expected_doc_ids: list[str]
    expected_behavior: Literal["answer_with_citation"] | None
    expected_answer_points: list[str] = Field(default_factory=list)
    source_feedback_id: UUID


class GoldenExportResponse(BaseModel):
    cases: list[GoldenCase]
    trace_id: str


class GoldenExportQuery(BaseModel):
    format: ExportFormat = "json"
    start: StrictDate | None = Field(default=None, alias="from", description="후보 표시일(한국 날짜) 범위 시작, 없으면 처음부터")
    end: StrictDate | None = Field(default=None, alias="to", description="후보 표시일(한국 날짜) 범위 끝(그날 포함), 없으면 끝까지")
