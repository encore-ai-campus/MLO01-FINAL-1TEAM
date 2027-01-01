"""관계 · 충돌 쌍의 요청과 응답, 충돌 후보의 요청(응답은 `contracts/conflict_candidates.py`)."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import NormalizedReason, OptionalReason, RequiredReason
from rag_shared.request_limits import MaxChars, page_size
from rag_shared.source_check import DOC_ID_MAX

CLAUSE_MAX = 128  # knowledge_assertion.clause_ref VARCHAR(128)
DocId = Annotated[PgText, Field(min_length=1, max_length=DOC_ID_MAX)]
Clause = Annotated[PgText, StringConstraints(strip_whitespace=True, max_length=CLAUSE_MAX)]
PairPriority = Literal["setting", "document", "ask_owner", "each_own"]  # setting 은 회사 설정(`document_conflicts.priority`)을 따름
Description = Annotated[PgText, Field(min_length=1), MaxChars("concept_description_max_chars"), NormalizedReason]  # 용어의 설명과 같은 회사 설정
PageLimit = page_size("concept_candidate_limit")  # 사전 후보 목록과 같은 회사 설정(request_limits)


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReasonRequest(_Request):
    reason: RequiredReason


class NoteRequest(_Request):
    note: OptionalReason = None


class RestoreRequest(_Request):
    reason: OptionalReason = None


# --- 관계 -----------------------------------------------------------------------------------------------------


class RelationListQuery(_Request):
    doc_id: DocId | None = None
    relation_type: Annotated[PgText, Field(max_length=64)] | None = None
    status: Literal["active", "revoked"] = "active"
    limit: PageLimit
    cursor: PgText | None = None

    def page(self) -> str:
        return f"relations:{self.status}"


class RelationEnd(BaseModel):
    doc_id: str
    title: str | None  # 없는 문서이거나 열 수 없는 문서면 null
    restricted: bool  # 있지만 열 수 없는 문서(번호와 이 표시만)


class Relation(BaseModel):
    assertion_id: UUID
    relation_type: str
    subject: RelationEnd
    object: RelationEnd
    source_doc_id: str
    source_type: str  # rule(문서의 머리말에서) · manual(화면에서 등록)
    clause: str | None
    object_reference_code: str | None  # `references` 만: 가리키는 법령의 조문(`LAW-API-001872#제61조`, 법 전체면 `LAW-API-001872`)
    status: str
    is_active: bool


class RelationListResponse(BaseModel):
    relations: list[Relation]
    next_cursor: str | None
    trace_id: str


class RelationResponse(Relation):
    warnings: list[str] = []
    note: str | None = None  # 그래프 저장소(AGE)를 쓰는 서버에서 흐름도의 관계를 되살렸을 때만
    trace_id: str


# --- 관계 종류 ------------------------------------------------------------------------------------------------


class RelationTypeCreateRequest(_Request):
    relation_type: Annotated[str, Field(pattern=r"^[a-z][A-Za-z]{1,63}$")]  # DB CHECK 와 같음
    description: Description
    is_symmetric: bool = False


class RelationTypeUpdateRequest(_Request):
    """보낸 칸만 바꿈. 이름은 못 바꿈: 관계의 줄이 이름으로 가리킴."""
    description: Description = None
    is_symmetric: bool = None
    is_active: bool = None


class RelationType(BaseModel):
    relation_type: str
    description: str
    is_symmetric: bool
    is_active: bool
    built_in: bool  # 처음부터 있는 여섯. 설명만 고칠 수 있음
    relations: int  # 지금 켜진 관계의 수. 요청자가 볼 수 있는 것만


class RelationTypeListResponse(BaseModel):
    relation_types: list[RelationType]
    trace_id: str


class RelationTypeResponse(RelationType):
    warnings: list[str] = []
    trace_id: str


# --- 충돌 쌍 ---------------------------------------------------------------------------------------------------


class ConflictListQuery(_Request):
    doc_id: DocId | None = None
    status: Literal["approved", "revoked"] = "approved"
    limit: PageLimit
    cursor: PgText | None = None

    def page(self) -> str:
        return f"conflicts:{self.status}"


class PairTerms(_Request):
    """쌍의 조항과 우선순위. `clauses` 는 그 문서의 지금 조각에 있는 조만(`제3조`, 여럿이면 `제3조·제5조`, 빈 글은 문서 전체), `doc_ids` 와 같은 차례."""
    clauses: Annotated[list[Clause], Field(min_length=2, max_length=2)] | None = None
    priority: PairPriority | None = None
    priority_doc_id: DocId | None = None  # `priority` 가 document 일 때만
    reason: OptionalReason = None


class ConflictCreateRequest(PairTerms):
    doc_ids: Annotated[list[DocId], Field(min_length=2, max_length=2)]
    priority: PairPriority = "setting"


class CandidateApproveRequest(PairTerms):
    """`clauses` 를 안 보내면 찾은 두 줄이 든 조."""
    priority: PairPriority = "setting"


class CandidateListQuery(_Request):
    doc_id: DocId | None = None
    limit: PageLimit
    cursor: PgText | None = None

    def page(self) -> str:
        return "conflict-candidates"


class ConflictUpdateRequest(PairTerms):
    """보낸 칸만 바꿈. `clauses` 는 응답의 `documents` 와 같은 차례(문서 번호 순)."""


class PairDocument(BaseModel):
    doc_id: str
    title: str
    dept_owner: str
    dept_name: str
    clause: str  # 빈 글은 문서 전체
    is_current: bool  # 게시 중인 판이 있는지. 없으면 답변에 카드가 나오지 않음


class AppliedPriority(BaseModel):
    """지금 설정으로 셈한 것: 답변의 카드에 나가는 값."""
    doc_id: str | None
    text: str


class Conflict(BaseModel):
    conflict_id: UUID
    documents: list[PairDocument]  # 둘. 문서 번호 순
    priority: PairPriority
    priority_doc_id: str | None
    applied: AppliedPriority
    status: str
    is_active: bool  # 한쪽이 A급이 되면 꺼지고, 내려와도 사람이 확인할 때까지 꺼져 있음
    recheck: bool  # 새 판이 나왔거나 꺼진 채라 아직 맞는지 확인할 것


class ConflictListResponse(BaseModel):
    conflicts: list[Conflict]
    next_cursor: str | None
    trace_id: str


class ConflictResponse(Conflict):
    warnings: list[str] = []  # PRIORITY_UNDECIDED: 회사 설정으로는 어느 쪽을 따를지 정해지지 않음
    trace_id: str
