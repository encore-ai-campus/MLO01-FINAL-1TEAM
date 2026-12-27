"""정책 설정 조회 · 고치기 계약(`GET /admin/v1/settings/policies`, `PUT …/{key}`, 정책 설정화 계획 0.3)."""
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from rag_api.contracts.documents_admin import RequiredReason
from rag_api.contracts.packs import SyncState


class PolicyItem(BaseModel):
    key: str
    value: dict[str, Any]
    version: int  # system_setting.version, 행이 없으면 0
    is_default: bool
    is_valid: bool  # DB 값이 이 판의 검증을 통과하는지. false 면 value 는 지금 쓰는 값(이전 값), version 은 DB 판
    applied_version: int  # 응답한 APP 이 지금 쓰는 판(version 보다 작으면 아직 반영 전 · 검증 실패)


class PolicyListResponse(BaseModel):
    items: list[PolicyItem]


class PolicyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Annotated[StrictInt, Field(ge=0)]  # 지금 판(행이 없으면 0). 다르면 409 VERSION_MISMATCH
    value: dict[str, Any]
    reason: RequiredReason


class PolicySyncDetails(BaseModel):
    """저장은 커밋됨. 반영은 앱마다: `app` 은 응답한 APP 이 저장한 판(이상)을 쓰면 synced, 아니면 stale(다음 주기 갱신에서 따라옴).
    `pipe` 는 PIPE 도 읽는 키(upload_review_permissions · input_pii_policy · request_limits · upload_formats ·
    document_view_permissions · roles)만, 나머지 키는 null."""
    app: Literal["synced", "stale"]
    pipe: SyncState | None


class PolicyUpdateResponse(BaseModel):
    key: str
    value: dict[str, Any]
    version: int
    sync_details: PolicySyncDetails
    warnings: list[str] = Field(default=[], description="저장은 됐지만 알아야 할 것. 고른 모델이 쓰이지 않고 규칙이 답함: `WARN:MODEL_NOT_USED:<설정>:<champion 또는 shadow>:<까닭>`. "
                                                "`roles` 저장으로 겸직 부서의 A급이 새로 열린 사람의 수: `WARN:EXTRA_A_OPENED:<수>`. 없으면 이 칸이 없음")
