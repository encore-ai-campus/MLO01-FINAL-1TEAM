"""올릴 때 찾은 충돌 후보의 응답. 담당자의 할 일과 검수 화면의 변경점이 같이 씀."""
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

# 찾은 것이 있든 없든, 꺼 두었든 못 끝냈든 늘 같은 글: "없음"을 "충돌 없음"으로 읽지 않게
CONFLICTS_NOTE = "숫자가 다른 조항만 자동으로 찾습니다. 찾은 것이 없어도 충돌이 없다는 뜻은 아닙니다."


class CandidateDocument(BaseModel):
    doc_id: str
    title: str
    dept_owner: str
    dept_name: str


class CandidateLine(BaseModel):
    doc_id: str
    section_path: str
    text: str
    table_header: str | None  # 표의 줄이면 그 표의 머리글


class CandidateMatch(BaseModel):
    kinds: list[str]  # 금액 · 비율 · 기한 · 날짜 · 시각 · 횟수
    lines: list[CandidateLine]  # 둘. `documents` 와 같은 차례


class ConflictCandidate(BaseModel):
    task_id: UUID
    documents: list[CandidateDocument]  # 둘. 문서 번호 순
    kinds: list[str]
    created_at: datetime


class ConflictCandidateDetail(ConflictCandidate):
    matches: list[CandidateMatch]


class ConflictCandidateListResponse(BaseModel):
    candidates: list[ConflictCandidate]
    conflicts_note: str = CONFLICTS_NOTE
    next_cursor: str | None
    trace_id: str


class ConflictCandidateResponse(ConflictCandidateDetail):
    status: str
    conflicts_note: str = CONFLICTS_NOTE
    trace_id: str


class CandidateDecisionResponse(BaseModel):
    task_id: UUID
    status: str
    warnings: list[str] = []  # 개인정보로 보이는 글이 든 메모
    trace_id: str
