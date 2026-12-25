"""AI 답변 입출력(약속서 03B 2·3절). `result` 마다 다른 모델이고 03B 예시에 보이는 키만 냅니다."""
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictBool, StringConstraints

from rag_api.contracts.common import DiscoverableNotice, DocTypeOut, PgText, RelatedLaw, SourceTier, Status
from rag_shared.limit_settings import request_limit
from rag_shared.source_check import DOC_ID_MAX


HISTORY_MAX_TURNS = request_limit("qa_history_max_turns", required=False)
HISTORY_ITEM_MAX_CHARS = request_limit("qa_history_item_max_chars", required=False)


class ConversationTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: Annotated[PgText, StringConstraints(strip_whitespace=True, min_length=1, max_length=HISTORY_ITEM_MAX_CHARS)]


class QARequest(BaseModel):
    # 한도는 공용 YAML에서 서버 시작 때 읽음
    question: Annotated[PgText, StringConstraints(strip_whitespace=True, min_length=1, max_length=request_limit("qa_question_max_chars"))]  # 앞뒤 공백은 지우고 셈
    doc_ids: list[Annotated[PgText, Field(max_length=DOC_ID_MAX)]] = Field(default=[], max_length=request_limit("qa_doc_ids_max_items"))
    previous_query: Annotated[PgText, StringConstraints(strip_whitespace=True, max_length=request_limit("qa_previous_query_max_chars"))] | None = None
    history: list[ConversationTurn] = Field(default=[], max_length=HISTORY_MAX_TURNS)
    from_ojt: StrictBool = False


class GuideNotice(BaseModel):
    """글만 있는 안내(03B 3.3 personal_data_guide·legal_disclaimer)."""
    kind: Literal["personal_data_guide", "legal_disclaimer"]
    text: str


class ScheduledNotice(BaseModel):
    """시행 예정 개정판 안내(03B 3.3, 5-08). 인용 문서마다."""
    kind: Literal["scheduled_revision"]
    doc_id: str
    effective_from: date
    text: str


class Sentence(BaseModel):
    text: str
    citations: list[str]  # 근거 chunk_id. 모두 evidence 안


class Evidence(BaseModel):
    """답변에 쓴 근거 조항(03B 3.1). 그 밖의 필드는 03A documents 와 같은 뜻."""
    chunk_id: str
    doc_id: str
    title: str
    dept_owner: str
    dept_name: str
    section_path: str
    clause_label: str  # 화면 표시용 [문서명 제N조]
    text: str          # 조항 전문(chunks.content)
    doc_type: DocTypeOut  # 사규·표준 양식·외부 참고 사례를 가르는 기준(source_tier 로는 표준 양식과 외부 사례를 못 가름)
    source_tier: SourceTier
    source_badge: Literal["official"] | None
    version_id: UUID
    doc_version: str
    effective_from: date
    version_badge: Literal["scheduled", "unverified"] | None


class ConflictClause(BaseModel):
    """전사·부서 충돌 병기 카드(03B 3.2). 그래프 메타 conflicts 항목 그대로 + 이 충돌이 걸린 근거 문서."""
    source_doc_id: str
    target_doc_id: str
    target_title: str
    clause_pair: str
    priority_rule: str


class Excerpt(BaseModel):
    """대체 응답의 원문 발췌(03B 3.5)."""
    chunk_id: str
    doc_id: str
    title: str
    doc_type: DocTypeOut
    section_path: str
    text: str
    effective_from: date
    version_badge: Literal["scheduled", "unverified"] | None


class Answered(BaseModel):
    result: Literal["answered"] = "answered"
    header: str | None  # 인용에 1순위가 없고 2순위만일 때의 머리말(R1)
    answer: list[Sentence]
    evidence: list[Evidence]
    conflict_clauses: list[ConflictClause]
    notices: list[DiscoverableNotice | ScheduledNotice | GuideNotice]
    related_laws: list[RelatedLaw]  # 세 result 모두(qa_answer.md 3절). 근거·인용과 따로
    status: Status
    trace_id: str


class InsufficientEvidence(BaseModel):
    result: Literal["insufficient_evidence"] = "insufficient_evidence"
    message: str
    notices: list[DiscoverableNotice | GuideNotice]
    suggested_questions: list[str]
    related_laws: list[RelatedLaw]  # 세 result 모두(qa_answer.md 3절). 근거·인용과 따로
    status: Status
    trace_id: str


class FallbackExcerpts(BaseModel):
    result: Literal["fallback_excerpts"] = "fallback_excerpts"
    excerpts: list[Excerpt]
    notices: list[DiscoverableNotice | ScheduledNotice | GuideNotice]  # 답변과 같은 모양. 지금은 존재 공개 안내만
    related_laws: list[RelatedLaw]  # 세 result 모두(qa_answer.md 3절). 근거·인용과 따로
    status: Status
    trace_id: str


QAResponse = Annotated[Answered | InsufficientEvidence | FallbackExcerpts, Field(discriminator="result")]
