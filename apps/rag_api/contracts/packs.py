"""업무 팩 조회 · 전환 계약(설정 API 명세 v0.5 3.1 · 3.2)."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_api.contracts.common import PgText
from rag_api.contracts.documents_admin import OptionalReason

SyncState = Literal["synced", "stale", "unreachable"]
PackStatus = Literal["synced", "partial_sync"]


class SyncDetails(BaseModel):
    app: Literal["synced"] = "synced"
    pipe: SyncState


class PackListResponse(BaseModel):
    active_pack: str
    available_packs: list[str]
    status: PackStatus
    sync_details: SyncDetails
    trace_id: str


class PackSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active_pack: Annotated[PgText, Field(min_length=1, max_length=32)]
    reason: OptionalReason = None


class PackSwitchResponse(BaseModel):
    active_pack: str
    available_packs: list[str]
    status: PackStatus
    sync_details: SyncDetails
    warnings: list[str] = []
    trace_id: str
