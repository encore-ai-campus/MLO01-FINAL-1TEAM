"""관계의 요청과 응답."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import OptionalReason, RequiredReason
from rag_shared.request_limits import page_size
from rag_shared.source_check import DOC_ID_MAX

DocId = Annotated[PgText, Field(min_length=1, max_length=DOC_ID_MAX)]
PageLimit = page_size("concept_candidate_limit")  # 사전 후보 목록과 같은 회사 설정(request_limits)


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReasonRequest(_Request):
    reason: RequiredReason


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
    status: str
    is_active: bool


class RelationListResponse(BaseModel):
    relations: list[Relation]
    next_cursor: str | None
    trace_id: str


class RelationResponse(Relation):
    warnings: list[str] = []
    trace_id: str
