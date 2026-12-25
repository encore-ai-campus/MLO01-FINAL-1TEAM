"""신고 접수 요청과 응답."""
import unicodedata
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator

from rag_api.contracts.common import ApiError, PgText
from rag_api.documents.service import parse_chunk_id
from rag_shared.errors import ErrorDetail
from rag_shared.limit_settings import request_limit
from rag_shared.source_check import CHUNK_ID_MAX

ANSWER_MAX = request_limit("feedback_answer_max_chars", required=False)
COMMENT_MAX = request_limit("feedback_comment_max_chars", required=False)
CITATION_MAX = request_limit("feedback_cited_chunk_ids_max_items", required=False)


def _normalize(value):
    return unicodedata.normalize("NFC", value.strip()) if isinstance(value, str) else value


Normalized = BeforeValidator(_normalize)
ChunkId = Annotated[PgText, Field(max_length=CHUNK_ID_MAX)]
FeedbackField = Literal["question", "answer", "comment"]


class FeedbackRequest(BaseModel):
    feedback_type: Literal["like", "error_report", "revision_request"]
    question: Annotated[PgText, Field(min_length=1, max_length=request_limit("qa_question_max_chars")), Normalized]
    answer: Annotated[PgText, Field(max_length=ANSWER_MAX), Normalized] | None = None
    comment: Annotated[PgText, Field(max_length=COMMENT_MAX), Normalized] | None = None
    cited_chunk_ids: list[ChunkId] = Field(default_factory=list, max_length=CITATION_MAX)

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
