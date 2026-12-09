"""OJT 추천 질문 조회 응답(설정 API 명세 2.1)."""
from typing import Literal

from pydantic import BaseModel


class OjtQuestionsResponse(BaseModel):
    audience: Literal["department", "public"]
    dept_code: str | None
    questions: list[str]
    trace_id: str
