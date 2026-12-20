"""정책 설정 조회 · 고치기 계약(`GET /admin/v1/settings/policies`, `PUT …/{key}`, 정책 설정화 계획 0.3)."""
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from rag_api.contracts.documents_admin import RequiredReason
from rag_api.contracts.packs import SyncDetails


class PolicyItem(BaseModel):
    key: str
    value: dict[str, Any]
    version: int  # system_setting.version, 행이 없으면 0
    is_default: bool


class PolicyListResponse(BaseModel):
    items: list[PolicyItem]


class PolicyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Annotated[StrictInt, Field(ge=0)]  # 지금 판(행이 없으면 0). 다르면 409 VERSION_MISMATCH
    value: dict[str, Any]
    reason: RequiredReason


class PolicyUpdateResponse(BaseModel):
    key: str
    value: dict[str, Any]
    version: int
    sync_details: SyncDetails | None = None  # PIPE 도 읽는 키(document_workflow_policy · input_pii_policy)만
