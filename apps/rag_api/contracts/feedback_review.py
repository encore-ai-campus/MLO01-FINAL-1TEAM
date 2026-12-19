"""관리자 신고 검수의 목록 필터 · 커서, 상세 · 처리 · Golden QA 후보 내보내기의 요청과 응답."""
from datetime import UTC, datetime
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from rag_api.contracts.common import ApiError, PgText
from rag_api.contracts.documents_admin import StrictDate
from rag_api.contracts.feedback import COMMENT_MAX, Normalized
from rag_shared.limit_settings import request_limit

REVIEW_LIMIT_DEFAULT = request_limit("feedback_review_limit_default", required=False)
REVIEW_LIMIT_MAX = request_limit("feedback_review_limit_max", required=False)
ReviewStatus = Literal["open", "in_review", "resolved", "dismissed"]
FeedbackType = Literal["like", "error_report", "revision_request"]
ReviewSort = Literal["newest", "oldest"]
DEFAULT_STATUS = "open,in_review"
DEFAULT_TYPES = "error_report,revision_request"
ExportFormat = Literal["json", "csv"]


def review_cursor(sort: ReviewSort, created_at: datetime, feedback_id: UUID) -> str:
    stamp = created_at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return f"{sort}|{stamp}|{feedback_id}"


class ReviewListQuery(BaseModel):
    status: PgText = Field(default=DEFAULT_STATUS, description="open, in_review, resolved, dismissed 중 쉼표로 구분한 목록")
    type: PgText | None = Field(default=None, description="like, error_report, revision_request 중 쉼표로 구분한 목록")
    sort: ReviewSort = "newest"
    limit: int = Field(default=REVIEW_LIMIT_DEFAULT, ge=1, le=REVIEW_LIMIT_MAX)
    cursor: PgText | None = None
    golden: bool = False

    @field_validator("status", "type")
    @classmethod
    def check_csv(cls, value, info):
        if value is None:
            return None
        choices = get_args(ReviewStatus if info.field_name == "status" else FeedbackType)
        parts = [part.strip() for part in value.split(",")]
        if any(part not in choices for part in parts):
            raise ValueError("허용된 값을 쉼표로 구분해 입력하세요.")
        return ",".join(parts)

    @field_validator("golden", mode="before")
    @classmethod
    def check_golden(cls, value):
        if isinstance(value, str) and value not in ("true", "false"):
            raise ValueError("true 또는 false를 입력하세요.")
        return value

    def cursor_key(self) -> tuple[datetime, UUID] | None:
        if self.cursor is None:
            return None
        try:
            direction, stamp, identifier = self.cursor.split("|")
            created_at, feedback_id = datetime.fromisoformat(stamp), UUID(identifier)
            if direction == self.sort and created_at.tzinfo is not None:
                if review_cursor(self.sort, created_at, feedback_id) == self.cursor:
                    return created_at, feedback_id
        except (ValueError, OverflowError):
            pass
        raise ApiError(422, "VALIDATION_FAILED", "cursor가 올바르지 않습니다.")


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


class FeedbackDetail(ReviewListItem):
    answer: str | None = Field(description="못 보는 A급 · 머리말 손상 · 계보 미확인 인용이 하나라도 있으면 null")
    evidence: list[Evidence]


class FeedbackDetailResponse(FeedbackDetail):
    trace_id: str


class FeedbackUpdateResponse(FeedbackDetail):
    warnings: list[Literal["WARN:PII_IN_REASON"]]
    trace_id: str


class FeedbackUpdateRequest(BaseModel):
    """보낸 필드만 바꿈. `resolution_note` 를 null 이나 빈 글로 보내면 메모를 지움."""
    model_config = ConfigDict(extra="forbid")
    review_status: ReviewStatus | None = None
    resolution_note: Annotated[PgText, Field(max_length=COMMENT_MAX), Normalized] | None = None
    is_golden_candidate: bool | None = None

    @model_validator(mode="after")
    def check_any(self):
        values = (self.review_status, self.is_golden_candidate)
        if all(value is None for value in values) and "resolution_note" not in self.model_fields_set:
            raise ValueError("review_status, resolution_note, is_golden_candidate 중 하나 이상을 보내세요.")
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
