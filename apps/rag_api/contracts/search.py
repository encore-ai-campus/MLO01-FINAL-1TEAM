"""문서·용어 바로 찾기 입출력(약속서 03A 2·3·4절). 점수 원값·검색 추적은 담지 않습니다."""
import re
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictInt, StringConstraints, field_validator

from rag_api.contracts.common import DOC_TYPES, DiscoverableNotice, DocTypeOut, PgText, RelatedLaw, SourceTier, Status
from rag_shared.request_limits import at_most, default_of, max_chars, max_items
from rag_shared.source_check import DEPT_CODE_MAX, DOC_ID_MAX

DocType = Literal[DOC_TYPES]  # 약속서 00 5절
CURSOR_MAX = 64  # 서버가 만드는 커서(search/service.py)의 형식. 회사 정책이 아님
SearchQuery = Annotated[PgText, StringConstraints(strip_whitespace=True, min_length=1), max_chars("search_query_max_chars")]


class SearchRequest(BaseModel):
    # 회사가 정하는 한도는 이 요청이 고정한 설정(request_limits)에서 읽음
    query: SearchQuery
    dept_filter: Annotated[list[Annotated[PgText, Field(max_length=DEPT_CODE_MAX)]],
                           max_items("search_dept_filter_max_items")] = []  # 입력 한도(adapters.md §1)
    doc_types: list[DocType] = Field(default=[], max_length=len(DOC_TYPES))
    limit: Annotated[int, Field(ge=1), at_most("search_limit_max")] = Field(
        default_factory=default_of("search_limit_default"))
    include_benchmark: bool = False
    cursor: PgText | None = Field(default=None, max_length=CURSOR_MAX)


class Snippet(BaseModel):
    chunk_id: str
    section_path: str
    text: str


class DocumentHit(BaseModel):
    doc_id: str
    title: str
    dept_owner: str
    dept_name: str
    doc_type: DocTypeOut
    source_tier: SourceTier
    version_id: UUID
    doc_version: str
    effective_from: date
    version_badge: Literal["scheduled", "unverified"] | None
    snippets: list[Snippet]


class TermCard(BaseModel):
    concept_id: str
    canonical_term: str
    definition: str
    matched_text: str
    dept_owner: str


class ConceptChip(BaseModel):
    concept_id: str
    canonical_term: str


class SearchResponse(BaseModel):
    total: int
    active_pack: str
    documents: list[DocumentHit]
    reference_templates: list[DocumentHit]  # 공공 표준 양식(standard_template)
    reference_cases: list[DocumentHit]      # 외부 참고 사례(benchmark_reference). include_benchmark 일 때만 채워짐
    term_cards: list[TermCard]
    concepts: list[ConceptChip]
    notices: list[DiscoverableNotice]
    related_laws: list[RelatedLaw]  # 첫 쪽만. documents·total 과 따로
    next_cursor: str | None
    status: Status
    trace_id: str


class ArchiveSearchRequest(BaseModel):
    query: SearchQuery
    as_of_date: date | None = None
    doc_id: Annotated[PgText, Field(min_length=1, max_length=DOC_ID_MAX)] | None = None
    limit: Annotated[StrictInt, Field(ge=1), at_most("archive_limit_max")] = Field(
        default_factory=default_of("archive_limit_default"))

    @field_validator("as_of_date", mode="before")
    @classmethod
    def parse_calendar_date(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("as_of_date must be YYYY-MM-DD")
        return date.fromisoformat(value)


class ArchiveHit(BaseModel):
    doc_id: str
    title: str
    doc_type: DocTypeOut
    doc_version: str
    version_status: Literal["active", "archived"]
    is_current: bool
    effective_from: date
    effective_to: date | None
    snippet: str


class ArchiveSearchResponse(BaseModel):
    results: list[ArchiveHit]
    status: Status
    trace_id: str
