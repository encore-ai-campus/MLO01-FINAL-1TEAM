"""문서 관리 API 요청 · 응답 모델(documents_admin.md §2~§8, 계획 §4 PR 5 · PR 6)."""
import re
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool

from rag_api.contracts.common import DocTypeOut, PgText
from rag_api.contracts.conflict_candidates import CONFLICTS_NOTE, ConflictCandidateDetail
from rag_api.contracts.documents import DiffHunk
from rag_api.shared.reasons import normalize_reason
from rag_shared.errors import ErrorDetail
from rag_shared.policy_settings.document_permissions import ManageAction
from rag_shared.request_limits import MaxChars
from rag_shared.source_check import DEPT_CODE_MAX
from rag_shared.upload_formats import MARKDOWN, FormatName

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_strict_date(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise ValueError("YYYY-MM-DD 형식의 날짜여야 합니다.")
    return date.fromisoformat(value)


NormalizedReason = BeforeValidator(normalize_reason)
RequiredReason = Annotated[PgText, Field(min_length=1), MaxChars("reason_max_chars"), NormalizedReason]
OptionalReason = Annotated[PgText, Field(min_length=1), MaxChars("reason_max_chars"), NormalizedReason] | None
StrictDate = Annotated[date, BeforeValidator(_parse_strict_date)]
DeptCode = Annotated[PgText, Field(min_length=1, max_length=DEPT_CODE_MAX)]

DocumentListView = Literal["review", "draft", "expiring", "unverified", "all"]
DocumentState = Literal["published", "review_new", "draft", "abandoned", "unpublished"]
SecurityLevel = Literal["A", "B", "C", "D"]
VersionStatus = Literal["active", "pending_review", "archived", "rejected"]
RestoreKind = Literal["approve", "rollback", "reactivate"]
PiiKind = Literal["resident_registration_number", "driver_license_number", "card_number", "account_number", "passport_number", "phone_number", "salary"]
RestoreJobState = Literal["queued", "processing", "done", "skipped", "failed"]
PendingReviewReasonOut = Annotated[
    str, Field(json_schema_extra={"enum": ["low_confidence", "sensitive_dept", "manual_review"]})
]
ReviewReasonOut = Annotated[
    str, Field(json_schema_extra={"enum": ["low_confidence", "sensitive_dept", "quarterly_overdue", "manual_review"]})
]


# --- 요청 -----------------------------------------------------------------------------------------------------


class DocumentListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: DocumentListView = "all"
    dept_owner: DeptCode | None = None
    q: Annotated[PgText, MaxChars("document_query_max_chars")] | None = None


class RejectVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: RequiredReason


class OptionalReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: OptionalReason = None


class UnpublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: RequiredReason


class ExtendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effective_to: StrictDate | None
    reason: OptionalReason = None


class AclUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    security_level: SecurityLevel | None = None
    allowed_depts: list[DeptCode] | None = None
    dept_owner: DeptCode | None = None
    reason: OptionalReason = None


class AclRollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    log_id: UUID
    reason: OptionalReason = None


class DiscoverableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_discoverable: StrictBool


class RollbackVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_version_id: UUID
    reason: OptionalReason = None


class ReactivateVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: UUID
    effective_to: StrictDate | None = None
    reason: OptionalReason = None


# --- 응답 -----------------------------------------------------------------------------------------------------


class CurrentVersionSummary(BaseModel):
    version_id: UUID
    doc_version: str
    effective_from: date
    effective_to: date | None


class PendingVersionSummary(BaseModel):
    version_id: UUID
    doc_version: str
    review_reason: PendingReviewReasonOut | None
    recommended_dept_owner: str
    effective_from: date
    uploaded_at: datetime
    can_approve: bool = True
    can_reject: bool = True
    source_format: FormatName = Field(MARKDOWN, description="올린 파일의 형식. `md` 가 아니면 서버가 글로 바꾼 판")
    warnings: list[str] = Field([], description="글로 바꾸며 달라지거나 빠진 것. `WARN:CONVERT_{이름}:{개수}`, 쪽을 알면 뒤에 `:p3,p5-7`. "
                                             "걸린 개인정보도 여기에 종류와 개수로: `WARN:CONVERT_PII_{종류}:{개수}`(쪽이 있으면 그림에서 숫자를 잘못 읽어 자리를 짚지 못한 것), `WARN:SALARY_HIDDEN:{개수}` 는 특정 사람의 급여로 찾은 자리의 수, `WARN:SALARY_LEFT:{개수}` 는 급여인지, 누구의 것인지 사람이 확인할 금액의 수. 가리지 않은 글이라 자리는 변경점의 `findings` 에서 봄. "
                                             "`SCANNED_PAGE` 는 그림에서 읽은 쪽, `STAMP` 는 도장에 가린 글이 빠졌을 수 있는 쪽, `MAYBE_TABLE` 은 조각의 자리로 세운 표나 줄, `CHART_READ` 는 그래프에서 읽은 값이라 원본과 견줌. 이관한 문서의 새 판이면 `WARN:DEPT_OWNER_DIFF`(다시 분류한 부서가 문서의 부서와 다름)와 `WARN:CHANGED_SINCE_IMPORT`(이관한 뒤 사람이 부서 · 등급을 바꿨거나 판을 되돌림)")


class DocumentFlags(BaseModel):
    expiring: bool
    unverified: bool


class AdminDocument(BaseModel):
    doc_id: str
    title: str | None
    doc_type: DocTypeOut
    dept_owner: str
    security_level: SecurityLevel
    allowed_depts: list[str]
    is_discoverable: bool
    state: DocumentState
    current: CurrentVersionSummary | None
    pending: PendingVersionSummary | None
    review_reason: ReviewReasonOut | None
    last_verified_at: datetime | None
    verify_due_on: date | None
    flags: DocumentFlags
    allowed_actions: list[ManageAction]  # 이 사람이 이 문서에 할 수 있는 일. 승인 · 반려는 `pending` 의 두 칸
    abandoned_at: datetime | None
    updated_at: datetime


class LastRejection(BaseModel):
    reason: str | None
    rejected_at: datetime


class AdminDraftDocument(AdminDocument):
    last_rejection: LastRejection | None


class AdminDocumentListResponse(BaseModel):
    documents: list[AdminDraftDocument | AdminDocument]
    trace_id: str


class VersionRejection(BaseModel):
    reason: str | None
    rejected_by: str | None
    rejected_at: datetime


class SupersededRejection(BaseModel):
    reason: None = None
    superseded: Literal[True] = True


class ArchivedRejection(BaseModel):
    """판을 만든 분기의 감사가 장기 보관으로 옮겨져, 누가 왜 반려했는지 여기서는 알 수 없음."""
    reason: None = None
    archived: Literal[True] = True


class AdminVersionItem(BaseModel):
    version_id: UUID
    doc_version: str
    version_status: VersionStatus
    effective_from: date
    effective_to: date | None
    created_at: datetime
    has_chunks: bool
    pii_purged: bool
    source_format: FormatName = Field(description="올린 파일의 형식. `md` 가 아니면 서버가 글로 바꾼 판")
    rejection: VersionRejection | SupersededRejection | ArchivedRejection | None = None


class RestoreJobSummary(BaseModel):
    job_id: UUID
    state: Literal["queued", "processing"]


class AdminDocumentDetailResponse(AdminDocument):
    versions: list[AdminVersionItem]
    restore_job: RestoreJobSummary | None
    replaced_by_doc_id: str | None = Field(description="이 표준 양식을 대신한 자사 사규. 게시돼 있고 볼 수 있을 때만, 아니면 null")
    trace_id: str


class DiffVersionRef(BaseModel):
    version_id: UUID
    doc_version: str


class DiffFrontmatter(BaseModel):
    dept_owner: str
    allowed_depts: list[str]
    security_level: SecurityLevel
    effective_from: date | None
    review_reason: str | None


class PiiFinding(BaseModel):
    kind: PiiKind
    line: int | None = Field(description="머리말을 뗀 본문의 몇 번째 줄(1부터). 머리말(제목 · 장 이름 · 출처 · 용어)에서 걸렸으면 null")
    text: str = Field(description="그 줄의 글. 줄이 바뀌는 곳에서 갈라진 번호면 이어진 줄을 모두, 아주 긴 줄이면 걸린 자리의 앞뒤만")
    start: int = Field(description="`text` 안의 자리(유니코드 글자, 0부터)")
    end: int = Field(description="`text` 안의 끝나는 자리(이 글자는 들지 않음)")
    score: float | None = Field(description="0.01 ~ 1. 클수록 확실함. 통계로 잰 확률이 아니라 규칙마다 정한 값임. 점수를 두기 전에 찾은 것은 null")


class VersionDiffResponse(BaseModel):
    doc_id: str
    base: DiffVersionRef | None
    target: DiffVersionRef
    frontmatter: DiffFrontmatter
    hunks: list[DiffHunk]
    is_coarse: bool  # 줄이 되풀이되는 긴 글이라 줄 단위로 견주지 못하고, 바뀐 자리 전체를 지움 · 더함 한 덩어리로 냄
    findings: list[PiiFinding] = Field(description="걸린 개인정보. 하나라도 있으면 검수로 온 것이고, 앞에서부터. 특정 사람의 급여(`salary` 이고 점수가 회사가 정한 값 `input_pii_policy.salary_person_score` 부터, 기본 0.7)가 있으면 승인할 때 사유가 꼭 있어야 함")
    conflicts: list[ConflictCandidateDetail]  # 숫자가 다른 조항. 상대 문서를 볼 수 있는 것만
    conflicts_note: str = CONFLICTS_NOTE
    trace_id: str


class AdminDocumentResponse(AdminDocument):
    warnings: list[str] = Field(default_factory=list)
    trace_id: str


class AdminDocumentAclResponse(AdminDocumentResponse):
    audit_log_id: UUID | None = None


class RestoreAccess(BaseModel):
    security_level: SecurityLevel
    allowed_depts: list[str]
    is_discoverable: bool


class RestoreAccessChange(BaseModel):
    before: RestoreAccess
    after: RestoreAccess


_ACCESS_CHANGE = "되돌리기 · 되살리기로 문서의 열람 값이 좁아지면 앞뒤 값. 그대로이거나 승인이거나, 요청자가 이 문서의 열람 값을 바꿀 수 없으면 null. 작업이 `done` 이어야 바뀜"


class RestoreJobAcceptedResponse(BaseModel):
    job_id: UUID
    status_url: str
    access_change: RestoreAccessChange | None = Field(default=None, description=_ACCESS_CHANGE)
    warnings: list[str] = Field(default_factory=list)
    trace_id: str


class RestoreJobStatusResponse(BaseModel):
    job_id: UUID
    doc_id: str
    kind: RestoreKind | None
    target_version_id: UUID | None
    state: RestoreJobState
    result_code: str | None
    requested_at: datetime | None
    finished_at: datetime | None
    access_change: RestoreAccessChange | None = Field(default=None, description=_ACCESS_CHANGE)
    trace_id: str


class ReasonValidationDetail(ErrorDetail):
    """사유 치명 개인정보 400 VALIDATION_FAILED 의 `error`(documents_admin.md §8·§9)."""
    issues: list[str] = Field(default_factory=list)


class ReasonValidationError(BaseModel):
    error: ReasonValidationDetail
