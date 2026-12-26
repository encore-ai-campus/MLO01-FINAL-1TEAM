"""관리자 감사 로그 조회 · CSV 내려받기의 쿼리, 커서와 응답(audit_logs.md 2 · 3절, 감사 조회 계획 v0.3 2 · 3절)."""
from datetime import date, datetime, timedelta
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

from rag_api.contracts.common import ApiError, PgText, TraceId, csv_choices, cursor_stamp, cursor_time
from rag_api.contracts.documents_admin import StrictDate
from rag_shared.audit import AUDIT_ACTIONS  # 감사 액션 한 곳(경계 계약 1.3 의 32종). DB 에 CHECK 가 없어 앱이 거름
from rag_shared.current_version import kst_date_range, kst_range_unconvertible
from rag_shared.request_limits import page_size
from rag_shared.source_check import DOC_ID_MAX

# 22차 회신 1-3: acl_denied 의 detail_json.reason 5종
DENIAL_REASONS = ("dept_forbidden", "grade_a_denied", "not_found", "role_required", "header_unreadable")
FILTER_FIELDS = {"action", "reason", "actor_user_id", "target_user_id", "doc_id", "trace_id"}
EXPORT_COLUMNS = ("created_at", "action", "actor_user_id", "actor_name", "actor_dept", "target_user_id", "ip_address",
                  "detail")


def _invalid(field: str, message: str) -> ApiError:
    return ApiError(422, "VALIDATION_FAILED", f"{field}: {message}", {"field": field})


def audit_cursor(created_at: datetime, log_id: UUID) -> str:
    return f"{cursor_stamp(created_at)}|{log_id}"


class AuditExportQuery(BaseModel):
    from_: StrictDate = Field(alias="from", description="한국 날짜 YYYY-MM-DD, 그날 포함")
    to: StrictDate = Field(description="한국 날짜 YYYY-MM-DD, 그날 포함. 기간은 설정한 일수(기본 366일)까지")
    action: Annotated[PgText, csv_choices(AUDIT_ACTIONS)] | None = Field(
        default=None, description=f"감사 액션 {len(AUDIT_ACTIONS)}종 중 쉼표로 구분한 목록: " + ", ".join(AUDIT_ACTIONS))
    reason: Annotated[PgText, csv_choices(DENIAL_REASONS)] | None = Field(
        default=None, description="acl_denied 중 detail.reason 이 이 값인 기록(사유 5종 중 쉼표로 구분한 목록, action 을 같이 주면 acl_denied 가 있어야 함): "
                                  + ", ".join(DENIAL_REASONS))
    actor_user_id: UUID | None = None
    target_user_id: UUID | None = None
    doc_id: Annotated[PgText, Field(min_length=1, max_length=DOC_ID_MAX)] | None = Field(
        default=None, description="detail.doc_id 가 이 문서인 기록과, 근거(detail.docs)에 이 문서가 있는 qa_answer")
    trace_id: TraceId | None = Field(default=None, description="detail.trace_id 가 이 번호인 기록. 답변의 trace_id 면 그 답변의 qa_answer 등")

    def window(self, max_days: int) -> tuple[datetime, datetime]:
        """KST 양끝 포함 → 한국 시각 `[시작, 끝)`. 순서 · 기간 상한은 `to` 의 422. DB 전에 부르는 검사라 `reason` 짝도 여기서."""
        if self.reason and "acl_denied" not in (self.action or "acl_denied").split(","):
            raise _invalid("reason", "action 에 acl_denied 가 있어야 합니다.")
        if self.to < self.from_:
            raise _invalid("to", "from 보다 앞설 수 없습니다.")
        if self.to - self.from_ >= timedelta(days=max_days):
            raise _invalid("to", f"기간은 {max_days}일까지입니다.")
        if side := kst_range_unconvertible(self.from_, self.to):
            raise _invalid("from" if side == "start" else "to", "조회할 수 없는 날짜입니다.")
        return kst_date_range(self.from_, self.to)

    def conditions(self) -> dict:
        """조회 감사(`audit_log_view`)에 남길 조회 조건. 값이 있는 것만, JSON 모양으로."""
        asked = self.model_dump(mode="json", by_alias=True, exclude_none=True, include={"from_", "to", *FILTER_FIELDS})
        if "trace_id" in asked:  # 그 줄의 `trace_id` 는 이 조회 요청의 번호
            asked["searched_trace_id"] = asked.pop("trace_id")
        return asked

    def filters(self) -> dict:
        """SQL 조건 값. 쉼표 목록은 배열로."""
        values = self.model_dump(exclude_none=True, include=FILTER_FIELDS)
        return {name: value.split(",") if name in ("action", "reason") else value for name, value in values.items()}


class AuditLogQuery(AuditExportQuery):
    limit: page_size("audit_limit")
    cursor: Annotated[PgText, Field(max_length=64)] | None = Field(default=None, description="앞 응답의 next_cursor")

    def cursor_key(self, start: datetime, end: datetime) -> tuple[datetime, UUID] | None:
        """커서의 (시각, log_id). 모양이 다시 만든 커서와 같고 요청 기간 `[start, end)` 안이어야 함."""
        if self.cursor is None:
            return None
        try:
            stamp, identifier = self.cursor.split("|")
            created_at, log_id = cursor_time(stamp), UUID(identifier)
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
    action: Annotated[str, Field(json_schema_extra={"enum": list(AUDIT_ACTIONS)})]
    actor: AuditActor | None
    target_user_id: UUID | None
    ip_address: str | None
    detail: dict = Field(description="감사의 상세. 모든 문서를 다루거나 볼 수 있는 사람이 아니면 via · trace_id 와 detail_hidden: true 만")


class AuditLogListResponse(BaseModel):
    logs: list[AuditLogItem]
    next_cursor: str | None
    trace_id: str


def export_filename(start: date, end: date) -> str:
    return f"audit_{start.isoformat()}_{end.isoformat()}.csv"
