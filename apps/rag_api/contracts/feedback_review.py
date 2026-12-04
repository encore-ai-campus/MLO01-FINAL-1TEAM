"""관리자 신고 검수 목록의 필터, 커서와 응답."""
from datetime import UTC, datetime
from typing import Literal, get_args
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from rag_api.contracts.common import ApiError, PgText
from rag_shared.limit_settings import request_limit

REVIEW_LIMIT_DEFAULT = request_limit("feedback_review_limit_default", required=False)
REVIEW_LIMIT_MAX = request_limit("feedback_review_limit_max", required=False)
ReviewStatus = Literal["open", "in_review", "resolved", "dismissed"]
FeedbackType = Literal["like", "error_report", "revision_request"]
ReviewSort = Literal["newest", "oldest"]
DEFAULT_STATUS = "open,in_review"
DEFAULT_TYPES = "error_report,revision_request"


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
