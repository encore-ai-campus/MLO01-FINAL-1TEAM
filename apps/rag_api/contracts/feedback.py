"""신고 접수 요청과 응답."""
import unicodedata
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator

from rag_api.contracts.common import ApiError, PgText, TraceId
from rag_api.documents.service import parse_chunk_id
from rag_shared import metrics
from rag_shared.errors import ErrorDetail
from rag_shared.request_limits import MaxChars, MaxItems
from rag_shared.source_check import CHUNK_ID_MAX


def _normalize(value):
    return unicodedata.normalize("NFC", value.strip()) if isinstance(value, str) else value


Normalized = BeforeValidator(_normalize)
ChunkId = Annotated[PgText, Field(max_length=CHUNK_ID_MAX)]
FeedbackType = Literal["like", "error_report", "revision_request"]
metrics.feedback_types(get_args(FeedbackType))
FeedbackField = Literal["question", "answer", "comment"]


class FeedbackRequest(BaseModel):
    feedback_type: FeedbackType
    question: Annotated[PgText, Field(min_length=1), MaxChars("qa_question_max_chars"), Normalized]
    answer: Annotated[PgText, MaxChars("feedback_answer_max_chars"), Normalized] | None = None
    comment: Annotated[PgText, MaxChars("feedback_comment_max_chars"), Normalized] | None = None
    cited_chunk_ids: Annotated[list[ChunkId], MaxItems("feedback_cited_chunk_ids_max_items")] = Field(default_factory=list)
    answer_trace_id: TraceId | None = Field(
        default=None, description="신고하는 답변의 trace_id. 이 요청자가 받은 답변이 아니거나 기록이 없으면 신고만 받고 잇지 않음")

    @field_validator("cited_chunk_ids")
    @classmethod
    def check_chunk_ids(cls, values: list[str]) -> list[str]:
        for chunk_id in values:
            parse_chunk_id(chunk_id)
        return values

    @model_validator(mode="after")
    def check_comment(self):
        if self.feedback_type == "like" and self.comment is not None:
            raise ValueError("좋아요에는 comment 를 보낼 수 없습니다.")
        return self


class FeedbackAccepted(BaseModel):
    feedback_id: UUID
    warnings: list[Literal["WARN:PII_IN_REASON"]]
    trace_id: str


class FeedbackValidationDetail(ErrorDetail):
    field: FeedbackField
    issues: list[str]


class FeedbackValidationError(BaseModel):
    error: FeedbackValidationDetail
