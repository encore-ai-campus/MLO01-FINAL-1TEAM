"""관리자 감사 로그 조회 · CSV 내려받기의 쿼리, 커서와 응답(audit_logs.md 2 · 3절, 감사 조회 계획 v0.3 2 · 3절)."""
from datetime import UTC, date, datetime, timedelta
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field

from rag_api.contracts.common import ApiError, PgText
from rag_api.contracts.documents_admin import StrictDate
from rag_shared.current_version import kst_date_range
from rag_shared.limit_settings import request_limit

AUDIT_LIMIT_DEFAULT = request_limit("audit_limit_default", required=False)
AUDIT_LIMIT_MAX = request_limit("audit_limit_max", required=False)
AUDIT_RANGE_MAX_DAYS = request_limit("audit_range_max_days", required=False)
AUDIT_EXPORT_MAX_ROWS = request_limit("audit_export_max_rows", required=False)
# init_v2.4.sql `auth_audit_log.action` 주석의 28종(= 감사 가드의 rag_app 27종 + doc_upload). DB 에 CHECK 가 없어 앱이 거름
ACTIONS = (
    "signup", "approve", "deactivate", "reactivate", "role_dept_change", "login", "acl_denied",
    "signup_revision_requested", "signup_reject", "doc_approve", "doc_reject", "doc_abandon", "doc_unpublish",
    "doc_verify", "doc_extend", "doc_expire", "doc_reactivate", "doc_acl_update", "doc_acl_rollback", "doc_rollback",
    "review_revoke", "builder_publish", "pack_switch", "dict_update", "relation_type_update", "doc_view", "doc_upload",
    "audit_log_view",
)
# 22차 회신 1-3: acl_denied 의 detail_json.reason 5종
DENIAL_REASONS = ("dept_forbidden", "grade_a_denied", "not_found", "role_required", "header_unreadable")
FILTER_FIELDS = {"action", "reason", "actor_user_id", "target_user_id", "doc_id"}
EXPORT_COLUMNS = ("created_at", "action", "actor_user_id", "actor_name", "actor_dept", "target_user_id", "ip_address",
                  "detail")


def _choices(allowed: tuple[str, ...]) -> AfterValidator:
    def check(value: str) -> str:
        parts = [part.strip() for part in value.split(",")]
        if any(part not in allowed for part in parts):
            raise ValueError("허용된 값을 쉼표로 구분해 입력하세요.")
        return ",".join(dict.fromkeys(parts))
    return AfterValidator(check)


def _invalid(field: str, message: str) -> ApiError:
    return ApiError(422, "VALIDATION_FAILED", f"{field}: {message}", {"field": field})


def audit_cursor(created_at: datetime, log_id: UUID) -> str:
    stamp = created_at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return f"{stamp}|{log_id}"


class AuditExportQuery(BaseModel):
    from_: StrictDate = Field(alias="from", description="한국 날짜 YYYY-MM-DD, 그날 포함")
    to: StrictDate = Field(description="한국 날짜 YYYY-MM-DD, 그날 포함. 기간은 설정한 일수(기본 366일)까지")
    action: Annotated[PgText, _choices(ACTIONS)] | None = Field(
        default=None, description="감사 액션 28종 중 쉼표로 구분한 목록: " + ", ".join(ACTIONS))
    reason: Annotated[PgText, _choices(DENIAL_REASONS)] | None = Field(
        default=None, description="acl_denied 중 detail.reason 이 이 값인 기록(사유 5종 중 쉼표로 구분한 목록, action 을 같이 주면 acl_denied 가 있어야 함): "
                                  + ", ".join(DENIAL_REASONS))
    actor_user_id: UUID | None = None
    target_user_id: UUID | None = None
    doc_id: Annotated[PgText, Field(min_length=1, max_length=request_limit("doc_id_max_chars"))] | None = Field(
        default=None, description="detail.doc_id 가 이 문서인 기록")

    def window(self) -> tuple[datetime, datetime]:
        """KST 양끝 포함 → UTC `[시작, 끝)`. 순서 · 기간 상한은 `to` 의 422. DB 전에 부르는 검사라 `reason` 짝도 여기서."""
        if self.reason and "acl_denied" not in (self.action or "acl_denied").split(","):
            raise _invalid("reason", "action 에 acl_denied 가 있어야 합니다.")
        if self.to < self.from_:
            raise _invalid("to", "from 보다 앞설 수 없습니다.")
        if self.to - self.from_ >= timedelta(days=AUDIT_RANGE_MAX_DAYS):
            raise _invalid("to", f"기간은 {AUDIT_RANGE_MAX_DAYS}일까지입니다.")
        return kst_date_range(self.from_, self.to)

    def conditions(self) -> dict:
        """조회 감사(`audit_log_view`)에 남길 조회 조건. 값이 있는 것만, JSON 모양으로."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=True, include={"from_", "to", *FILTER_FIELDS})

    def filters(self) -> dict:
        """SQL 조건 값. 쉼표 목록은 배열로."""
        values = self.model_dump(exclude_none=True, include=FILTER_FIELDS)
        return {name: value.split(",") if name in ("action", "reason") else value for name, value in values.items()}


class AuditLogQuery(AuditExportQuery):
    limit: int = Field(default=AUDIT_LIMIT_DEFAULT, ge=1, le=AUDIT_LIMIT_MAX)
    cursor: Annotated[PgText, Field(max_length=64)] | None = Field(default=None, description="앞 응답의 next_cursor")

    def cursor_key(self, start: datetime, end: datetime) -> tuple[datetime, UUID] | None:
        """커서의 (시각, log_id). 모양이 다시 만든 커서와 같고 요청 기간 `[start, end)` 안이어야 함."""
        if self.cursor is None:
            return None
        try:
            stamp, identifier = self.cursor.split("|")
            created_at, log_id = datetime.fromisoformat(stamp), UUID(identifier)
            if audit_cursor(created_at, log_id) == self.cursor and start <= created_at < end:
                return created_at, log_id
        except (ValueError, OverflowError):
            pass
        raise _invalid("cursor", "올바르지 않습니다.")


class AuditActor(BaseModel):
    user_id: UUID
    name: str | None
    dept_code: str | None
    role: str | None


class AuditLogItem(BaseModel):
    log_id: UUID
    created_at: datetime
    action: Annotated[str, Field(json_schema_extra={"enum": list(ACTIONS)})]
    actor: AuditActor | None
    target_user_id: UUID | None
    ip_address: str | None
    detail: dict


class AuditLogListResponse(BaseModel):
    logs: list[AuditLogItem]
    next_cursor: str | None
    trace_id: str


def export_filename(start: date, end: date) -> str:
    return f"audit_{start.isoformat()}_{end.isoformat()}.csv"
