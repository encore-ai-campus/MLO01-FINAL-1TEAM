"""OJT 추천 질문 조회 · 수정 계약(설정 API 명세 v0.5 2.1~2.3)."""
from typing import Literal

from pydantic import BaseModel, ConfigDict

from rag_api.contracts.common import PgText


class OjtQuestionsResponse(BaseModel):
    audience: Literal["department", "public"]
    dept_code: str | None
    questions: list[str]
    trace_id: str


class OjtQuestionsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    questions: list[PgText]
