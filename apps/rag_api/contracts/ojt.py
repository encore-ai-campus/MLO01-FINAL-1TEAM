"""OJT 추천 질문 조회 · 수정 계약(설정 API 명세 v0.5 2.1~2.3)."""
from typing import Literal

from pydantic import BaseModel, ConfigDict

from rag_api.contracts.common import PgText


class OjtQuestionsResponse(BaseModel):
    audience: Literal["department", "public"]
    dept_code: str | None
    questions: list[str]
    trace_id: str


class DepartmentOjtQuestions(BaseModel):
    dept_code: str
    questions: list[str]


class ManagedOjtQuestionsResponse(BaseModel):
    """요청자가 고칠 수 있는 추천 질문. `public` 은 공개 질문을 고칠 수 없는 부서 관리자에게 null."""
    public: list[str] | None
    departments: list[DepartmentOjtQuestions]
    trace_id: str


class OjtQuestionsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    questions: list[PgText]
