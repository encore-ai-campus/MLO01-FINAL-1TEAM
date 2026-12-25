"""통합 적재 API(약속서 03E v0.2, 재설계 v0.6 2.1, 14·15·16차 회신, pipeline.md §3): 권한 → 입력 검사 → 작업 예약 → 원본 저장 →
접수 확정 → `202`, 진행 상태.

v2.2 세 표(16차 3절): 작업 `pipeline_job` 을 `reserved` 로 먼저 넣고, S3 에 저장한 뒤 한 트랜잭션에 접수 기록 `document_intake` +
작업 `pending` + 감사 `doc_upload`(DB 계정 `rag_pipeline`). 확정된 S3 실패는 포기하며 저장 여부가 불명확하면 대조용 예약을 남깁니다.

반영(정제·마스킹·청크 분할·임베딩·게시)은 문서 처리 작업이 뒤에서 합니다. 여기서는 받기만 합니다.
"""
import asyncio
import contextlib
import hashlib
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import asyncpg
from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field
from starlette.datastructures import FormData

from rag_pipeline.config import DEFAULT_S3_IO_TIMEOUT_S, DEFAULT_SSE_POLL_S
from rag_pipeline.convert.guides import ERRORS_TEXT
from rag_pipeline.intake_store import (HEADER_TEXT_KEYS, Job, PgIntake, Reservation, S3_IO_TIMEOUT_S, TRANSIENT,
                                       normalize_warning_codes, reservation_conflict)
from rag_pipeline.settings_snapshot import request_pipe_departments
from rag_pipeline.storage import StorageError, UploadReservation, VersionRef, original_key
from rag_pipeline.upload_file import read_upload, upload_format
from rag_shared import audit
from rag_shared.auth_context import AuthContext, require_active
from rag_shared.cleanse import reason_pii as pii
from rag_shared.current_version import quarter  # noqa: F401
from rag_shared.errors import ApiError, ErrorDetail, error_responses
from rag_shared.policy import GRADE_A
from rag_shared.policy_settings import DEFAULTS, request_policy
from rag_shared.policy_settings.input_pii_policy import pii_phrase
from rag_shared.processing import read_source
from rag_shared.rate_limits import check_upload_context, enforce
from rag_shared.source_check import DOC_ID, ID_PREFIX, SOURCE_ORG_MAX, WHOLE, security_level, validate_source
from rag_shared.source_header import invalid, kept_values, with_header
from rag_shared.upload_formats import FORMATS, MARKDOWN, shown
from rag_shared.workflow_policy import (
    DocumentWorkflowPolicy,
    can_start_upload,
    can_use_upload_mode,
    evaluate_upload,
    request_workflow_policy as _workflow_policy,  # 요청에 고정한 스냅샷의 값
)

FORM_DOC_ID = re.compile(r"(IT|STD|BM)-[A-Z0-9_]+-[0-9]{3,}")  # 화면이 머리말 없는 새 문서에 직접 넣은 ID 의 형식
SOURCE_TYPE = {"benchmark_reference": "benchmark"}  # 접수 기록 source_type ← 문서 종류. 나머지는 같은 이름(15차 2절 5번)
# 머리말 글 값 · 업로드 사유의 개인정보(15차 1절 2번, 16차 2절 #7): 치명적인 것은 입구에서 400, 연락처·급여 모양은 경고만.
# 머리말은 내용 해시에 들어가 가리지 않고, 사유는 가린 값만 감사(doc_upload)에 남김. 검사할 머리말 키는 HEADER_TEXT_KEYS(intake_store)
FINAL = frozenset({"published", "pending_review", "rejected", "skipped", "failed"})
REASON_MAX = 200  # 업로드 사유는 이벤트 로그에만, 이 길이까지(pipeline.md §9)
POLL_S = DEFAULT_SSE_POLL_S  # 진행 상태 이벤트가 작업을 다시 보는 간격(화면 폴링과 같은 1초, 12차 회신 안건 3)

router = APIRouter(prefix="/admin/v1/ingestion/uploads")


def trace_id(request: Request) -> str:
    """요청마다 하나. 관리 기능과 같은 `adm-` 접두사(약속서 00 의 접두사 규칙, `/admin/v1`). 오류 본문과 `doc_upload` 가 같은 값을 씀."""
    if not hasattr(request.state, "trace_id"):
        request.state.trace_id = f"adm-{uuid.uuid4().hex}"
    return request.state.trace_id


@dataclass(frozen=True)
class DocInfo:
    """이미 있는 문서의 권한 · 워크플로우 판정에 쓰는 값."""
    dept_owner: str
    allowed_depts: tuple[str, ...]
    security_level: str
    doc_type: str = "official_policy"
    has_pending_review: bool = False


# 응답 모델(Swagger · 응답 검사). 필드 순서는 지금 내는 JSON 순서 그대로(약속서 03E 3 · 4.1 · 5절)
class Accepted(BaseModel):
    job_id: str
    status: Literal["accepted"]
    doc_id: str
    status_url: str
    events_url: str
    warnings: list[str] = Field(description="접수 시 확정한 경고 코드. 모르는 머리말 키는 WARN:UNKNOWN_KEY:redacted로 표시합니다.")
    trace_id: str


class JobView(BaseModel):
    """Job.view() 와 같은 필드 · 순서. trace_id 는 그 작업을 접수한 요청의 값(DB 열은 null 을 허용)."""
    job_id: str
    doc_id: str
    status: Literal["accepted", "processing", "published", "pending_review", "rejected", "skipped", "failed"]
    doc_version: str | None
    version_id: str | None
    queue_position: int | None
    errors: list[str] = Field(description=ERRORS_TEXT)
    warnings: list[str] = Field(description="접수 때의 경고와, 문서를 글로 바꾼 판이면 변환 경고"
                                "(`WARN:CONVERT_{이름}:{개수}`, 쪽을 알면 뒤에 `:p3,p5-7`). 없으면 빈 배열입니다.")
    accepted_at: str
    finished_at: str | None
    trace_id: str | None


class IssuesDetail(ErrorDetail):
    """입력 · 머리말 검사 오류의 `error`: 공통 필드 + 경계 계약 5.4 오류 코드 목록(약속서 03E 5절)."""
    issues: list[str] = []


class IssuesError(BaseModel):
    error: IssuesDetail


class MemoryIntake:
    """시험용 접수 기록(메모리). 운영은 `PgIntake`. `doc_ids` 는 자동 채번이 피할 이미 있는 문서 ID."""

    def __init__(self, doc_ids=()) -> None:
        self.jobs: dict[str, Job] = {}  # 접수 확정된 작업
        self.reserved: dict[str, str] = {}  # job_id → 문서 ID
        self.reservations: dict[str, Reservation] = {}  # job_id → 예약 메타
        self.abandoned: dict[str, tuple[str, str]] = {}  # job_id → (문서 ID, 결과 코드)
        self.doc_ids = set(doc_ids)
        self.denied: list[dict[str, Any]] = []  # acl_denied 감사 detail

    @contextlib.asynccontextmanager
    async def upload_session(self, job_id: str):
        yield self

    async def prepare_put(self, job_id: str, sha256: str, size: int) -> None:
        pass

    async def confirmed(self, job: Job) -> bool:
        return self.jobs.get(job.job_id) == job

    async def reserve(self, job_id: str, doc_id: str, *, uploader: str, new_doc: bool, trace_id: str,
                      assign: str | None = None, reservation: Reservation | None = None) -> str:
        if assign:
            used = [*self.doc_ids, *self.reserved.values(), *(j.doc_id for j in self.jobs.values()),
                    *(d for d, _ in self.abandoned.values())]
            doc_id = f"{assign}{max((int(k[len(assign):]) for k in used if k.startswith(assign) and k[len(assign):].isascii() and k[len(assign):].isdigit()), default=0) + 1:03d}"
        if new_doc and (doc_id in self.reserved.values() or any(j.doc_id == doc_id and j.status not in FINAL for j in self.jobs.values())):
            raise reservation_conflict()
        self.reserved[job_id] = doc_id
        if reservation is not None:
            self.reservations[job_id] = reservation
        return doc_id

    async def abandon(self, job_id: str, doc_id: str, code: str, trace_id: str) -> None:
        self.abandoned[job_id] = (self.reserved.pop(job_id), code)

    async def record_intake(self, job: Job, *, source_type: str, detail: dict[str, Any], ip: str | None) -> None:
        del self.reserved[job.job_id]
        self.jobs[job.job_id] = job

    async def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    async def acl_denied(self, actor, detail: dict[str, Any], ip: str | None, trace_id: str) -> None:
        self.denied.append(detail)


def header_pii(meta: dict[str, Any], kinds) -> tuple[list[str], list[str]]:
    """(막을 것, 경고) — `DATA:PII_IN_HEADER:{키}:{종류}`·`WARN:PII_IN_HEADER:{키}:{종류}`. `kinds` 는 막을 종류(설정)."""
    block, warn = [], []
    for key in HEADER_TEXT_KEYS:
        value = meta.get(key)
        text = " ".join(value) if isinstance(value, list) else value
        if not text:
            continue
        _, b, w = pii(str(text), kinds)
        block += [f"DATA:PII_IN_HEADER:{key}:{k}" for k in b]
        warn += [f"WARN:PII_IN_HEADER:{key}:{k}" for k in w]
    return block, warn


async def put_raw(state, doc_id: str, data: bytes, *, uploaded_by: str, intake_id: str, sha256: str,
                  source_format: str = MARKDOWN) -> VersionRef:
    """원천 저장소에 사전 확정한 SHA-256 과 원본을 저장해 주소·판 ID 를 받습니다.
    메타데이터는 대조가 빠진 접수를 되살릴 때 쓰는 `intake_id`·`uploaded_by` 만(16차 2절 #7, 사유는 감사에만, pipeline.md §9)."""
    timeout_s = S3_IO_TIMEOUT_S if S3_IO_TIMEOUT_S != DEFAULT_S3_IO_TIMEOUT_S else getattr(state.cfg, "s3_io_timeout_s", S3_IO_TIMEOUT_S)
    reservation = UploadReservation(intake_id=intake_id, uploaded_by=uploaded_by, size=len(data), sha256=sha256,
                                    media_type=FORMATS[source_format].media_type)
    async with asyncio.timeout(timeout_s):
        return await asyncio.to_thread(state.original_store.put_version, doc_id, reservation, data, sha256)


class _UploadDenied(ApiError):
    """문서 접근 거부의 감사 사유는 HTTP 오류 본문에 노출하지 않습니다."""

    def __init__(self, status: int, code: str, message: str,
                 reason: Literal["dept_forbidden", "grade_a_denied", "not_found", "role_required"]):
        super().__init__(status, code, message)
        self.reason = reason


def _can_see(ctx: AuthContext, existing: DocInfo | None) -> bool:
    """이 요청자에게 있는 문서인지. 관리자는 열람 부서(소속 · 겸직)에 들지 않은 A급만 볼 수 없음(16차 4절 #2)."""
    if existing is None:
        return False
    if ctx.role == "ADMIN" and existing.security_level != GRADE_A:
        return True
    whole = set() if ctx.role == "ADMIN" else set(WHOLE)
    return bool({ctx.dept_code, *ctx.extra_depts, *whole} & set(existing.allowed_depts))


def _check_access(
    ctx: AuthContext,
    mode: str,
    meta: dict[str, Any],
    existing: DocInfo | None,
    policy: DocumentWorkflowPolicy,
    **source: Any,  # 올린 형식과 늘 검수로 보낼 형식(`evaluate_upload`)
) -> tuple[bool, dict[str, Any]]:
    """409·404·403·422 및 검수 필요 여부(requires_review) · 접수 범위.
    볼 수 없는 문서의 새 버전은 404(존재를 알리지 않음, 약속서 00 4.2). 관리자도 열람 부서(소속 · 겸직)에 들지 않은 A급 문서는 404
    (16차 4절 #2). 문서 ID 는 겹칠 수 없어 새 문서의 409 는 볼 수 없어도 냄(단, 허용되지 않은 문서 유형·등급은 403 선차단).
    정책 판정과 새 판의 소관 부서 · 열람 값 불변 검사를 거쳐 `requires_review` 와 접수 때 확정한 열람 범위
    (`security_level` · `allowed_depts`, 등급을 적지 않은 새 판은 그때 문서 등급)를 돌려줍니다. 워커는 이 범위보다 넓게 게시하지 않음."""
    rule = policy.upload.roles[ctx.role]
    if mode == "new":
        if meta["doc_type"] not in rule.allowed_doc_types:
            raise _UploadDenied(403, "ROLE_REQUIRED", "이 역할은 해당 문서 유형을 업로드할 수 없습니다.", "role_required")
        if security_level(meta) not in rule.allowed_security_levels:
            raise _UploadDenied(403, "ROLE_REQUIRED", "이 역할은 해당 보안 등급을 지정할 수 없습니다.", "role_required")
        if existing:
            raise ApiError(409, "CONFLICT", "이미 있는 문서 ID 입니다.")
    if mode == "new_version" and not _can_see(ctx, existing):
        reason = "grade_a_denied" if existing and existing.security_level == GRADE_A else "not_found"
        raise _UploadDenied(404, "NOT_FOUND", "없는 문서입니다.", reason)
    if mode == "new_version" and existing is not None and meta.get("security_level") in (None, ""):
        eff_sec_level = existing.security_level
    else:
        eff_sec_level = security_level(meta)
    # new_version 에서는 기존 문서의 소관·유형·등급 권한을 먼저 확인한 뒤(타 부서/허용 밖 유형 → 403),
    # 본인 소관 문서의 소관 부서·ACL 변경 시도만 422(DATA:DEPT_OWNER_CHANGED / DATA:ACL_CHANGED)로 돌려줌.
    decision = evaluate_upload(
        policy,
        ctx,
        mode=mode,
        doc_type=meta["doc_type"],
        sec_level=eff_sec_level,
        dept_owner=existing.dept_owner if mode == "new_version" and existing is not None else meta["dept_owner"],
        existing_dept_owner=existing.dept_owner if existing else None,
        existing_doc_type=existing.doc_type if existing else None,
        existing_sec_level=existing.security_level if existing else None,
        existing_has_pending_review=existing.has_pending_review if existing else False,
        **source,
    )
    if not decision.allowed and decision.http_status == 403:
        raise _UploadDenied(403, decision.error_code, decision.message, decision.audit_reason or "role_required")
    if mode == "new_version" and existing is not None:
        changed = []  # 관리자도. 소관 부서(15차 2절 3번) · 열람 값(16차 4절 #8)은 관리 화면에서 먼저 바꿈
        if meta["dept_owner"] != existing.dept_owner:
            changed.append("DATA:DEPT_OWNER_CHANGED")
        level = meta.get("security_level")  # 적지 않은 등급은 문서 값을 이어받음(워커가 문서 값으로 씀)
        if set(meta["allowed_depts"]) != set(existing.allowed_depts) or (
            level not in (None, "") and str(level) != existing.security_level
        ):
            changed.append("DATA:ACL_CHANGED")
        if changed:  # 소관 부서만이면 전과 같은 문구
            what = "·".join({"DATA:DEPT_OWNER_CHANGED": "소관 부서", "DATA:ACL_CHANGED": "열람 값"}[c] for c in changed)
            raise invalid(changed, f"{what}{'를' if what.endswith('부서') else '을'} 바꾸려면 관리 화면에서 먼저 바꾼 뒤 올립니다.")
    if not decision.allowed:
        raise ApiError(decision.http_status, decision.error_code, decision.message)
    return decision.requires_review, {"security_level": eff_sec_level, "allowed_depts": list(meta["allowed_depts"])}


async def _uploader(request: Request, ctx: Annotated[AuthContext, Depends(require_active)]) -> AuthContext:
    if not can_start_upload(_workflow_policy(request), ctx):
        raise ApiError(403, "ROLE_REQUIRED", "문서 업로드 권한이 없습니다.")
    return ctx


Uploader = Annotated[AuthContext, Depends(_uploader)]


async def _deny(request: Request, ctx: AuthContext, detail: dict[str, Any]) -> None:
    """올리기 권한 거부를 감사에 남깁니다(16차 2절 #1)."""
    tid = trace_id(request)
    await request.app.state.intake.acl_denied(ctx.user_id, {**detail, "trace_id": tid}, audit.client_ip(request), tid)


async def _upload_role(request: Request, ctx: Annotated[AuthContext, Depends(require_active)]) -> AuthContext:
    await check_upload_context(request, ctx)
    try:
        return await _uploader(request, ctx)
    except ApiError as e:  # 다른 업로드 거부와 같은 모양. 역할 확인은 본문을 읽기 전이라 doc_id · mode 는 모름
        await _deny(request, ctx, {"via": "upload", "doc_id": None, "mode": None, "http_status": e.http_status,
                                   "reason": "role_required", "actor_role": ctx.role.lower()})
        raise


def form_values(form: FormData) -> dict[str, Any]:
    """화면 폼 → 보낸 칸만 든 값. 허용 부서는 여러 번 보내거나 쉼표로 이음."""
    values = dict(form)
    if "allowed_depts" in form:
        values["allowed_depts"] = [dept for sent in form.getlist("allowed_depts") for dept in str(sent).split(",")]
    return values


async def _revision_target(request: Request, ctx: AuthContext, doc_id: str) -> DocInfo | None:
    """머리말 없는 개정의 대상 문서. 업로드 방식이 막힌 역할과 문서 ID 가 아닌 글은 조회하지 않음(뒤의 검사가 지금 응답으로 거부)."""
    if not can_use_upload_mode(_workflow_policy(request), ctx, "new_version") or not DOC_ID.fullmatch(doc_id):
        return None
    return await request.app.state.lookup_doc(doc_id)


_TEXT = {"type": "string"}
# Swagger 글은 경로 등록 때 굳으므로 기본값 기준(계획 1.1 D2). 실제 400 문구는 요청 때 값
_PII_BLOCK_TEXT = pii_phrase(DEFAULTS["input_pii_policy"].block_types)
_PII_MASK_TEXT = pii_phrase(DEFAULTS["input_pii_policy"].mask_types)
# 올리기 요청 본문(약속서 03E 2절). 본문을 직접 읽어(request.form) FastAPI 가 모르므로 Swagger 에 손으로 적음
UPLOAD_BODY = {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
    "type": "object", "required": ["file", "mode"],
    "description": "머리말 없는 파일의 개정에서 칸을 보내지 않으면 앞 판의 값을 잇고, 빈 글자로 보내면 비웁니다. "
                   "`effective_from` · `effective_to` 는 잇지 않고, `security_level` 은 문서의 등급을 따릅니다.",
    "properties": {
        "file": {"type": "string", "format": "binary", "description": f"원본 파일. 기본은 {shown(FORMATS)}, 회사 설정에 따라 다름. "
                                                                      "Markdown 은 UTF-8, 나머지는 머리말 값을 아래 칸으로 보냄"},
        "mode": {"type": "string", "enum": ["new", "new_version"]},
        "doc_id": {"type": "string", "description": "mode=new_version 이면 필수(고른 문서). 머리말 없는 새 문서에서 비우면 서버가 매김"},
        "reason": {"type": "string", "description": f"올리는 까닭. 앞 200자만 업로드 기록에. {_PII_BLOCK_TEXT} "
                                                   f"모양이면 400, {_PII_MASK_TEXT} 모양은 가리고 경고"},
        "effective_to": {"type": "string", "format": "date", "description": "효력 종료일. 머리말이 있는 파일에도 넣을 수 있음"},
        # 아래는 파일에 머리말이 없을 때만(있는데 보내면 422). 뜻 · 허용 값은 경계 계약 5.4
        "title": _TEXT, "doc_type": {"type": "string", "enum": list(ID_PREFIX)},
        "knowledge_pack": {"type": "string", "description": "새 문서에서 보내지 않으면 회사가 켠 업무 팩"}, "dept_owner": _TEXT,
        "allowed_depts": {"type": "array", "items": _TEXT, "description": "같은 이름으로 여러 번 또는 쉼표로 이음(FIN,HR)"},
        "source_tier": {"type": "integer", "enum": [1, 2]}, "security_level": {"type": "string", "enum": ["A", "B", "C", "D"]},
        "effective_from": {"type": "string", "format": "date"}, "chapter_id": _TEXT, "chapter_name": _TEXT,
        "source_org": {"type": "string", "description": f"참고한 원문의 기관 이름. {SOURCE_ORG_MAX}자까지"},
        "source_url": {"type": "string", "format": "uri", "description": "참고한 원문의 주소(http · https)"}}}}}}}


@router.post("", status_code=202, summary="문서 올리기", openapi_extra=UPLOAD_BODY, responses=error_responses({
    400: (f"VALIDATION_FAILED: 머리말 글 값 · 업로드 사유에 {_PII_BLOCK_TEXT} 모양이 있음", IssuesError),
    401: None,
    403: "ROLE_REQUIRED: 워크플로우 정책상 허용되지 않은 역할·업로드 방식·문서 유형·보안 등급·소관 부서 · "
         "ACCOUNT_PENDING · ACCOUNT_REJECTED · ACCOUNT_INACTIVE",
    404: "NOT_FOUND: mode=new_version 인데 그 문서가 없거나 볼 수 없음, 열람 부서에 들지 않은 A급 문서의 새 판",
    409: "CONFLICT: mode=new 인데 그 문서 ID가 이미 등록됐거나, 같은 문서 ID의 업로드가 처리 중이거나, 검수 대기 판이 이미 있음",
    413: "파일이 크기 상한을 넘음. 받는 도중에 끊으므로 본문 모양이 다를 수 있음",
    422: ("VALIDATION_FAILED: 입력·머리말 검사에 걸림(error.issues 에 오류 코드 목록)", IssuesError),
    429: None,
    500: None,
    503: "SERVICE_UNAVAILABLE: 원본 S3 저장에 실패했거나, 일시 오류 재시도 후에도 PostgreSQL 접수 확정을 확인하지 못했습니다. "
         "마지막 커밋 응답이 유실된 경우 실제 접수가 기록되어 있을 수 있습니다. "
         "호출 한도를 확인하지 못한 경우에도 반환합니다.",
}))
async def upload(request: Request, ctx: Annotated[AuthContext, Depends(_upload_role)]) -> Accepted:
    """multipart: `file`(설정 `upload_formats.allowed`), `mode`(new|new_version), `doc_id`, `reason`, 머리말 없는 파일의 화면 입력(`source_header.FORM_KEYS`)."""
    form = await request.form()
    file, mode, target = form.get("file"), form.get("mode"), str(form.get("doc_id") or "").strip()
    formats = request_policy(request, "upload_formats")
    source_format = upload_format(file, formats.allowed)
    if mode not in ("new", "new_version"):
        raise invalid(["DATA:INVALID_VALUE:mode"])
    if mode == "new_version" and not target:
        raise invalid(["DATA:MISSING_FIELD:doc_id"])
    uploaded = await read_upload(file, source_format)
    formed = not uploaded.text.startswith("---")  # 머리말 없는 파일
    revising = formed and mode == "new_version"  # 머리말 없는 개정
    assign = None  # 머리말 없는 새 문서에 문서 ID 가 없으면 서버가 매김(명세 v0.5 2절). 검사는 순번 000 으로 하고 예약 때 번호를 정함
    if mode == "new" and formed:
        if target and not FORM_DOC_ID.fullmatch(target):
            raise invalid(["DATA:INVALID_VALUE:doc_id"], "문서 ID 형식이 아닙니다(예: IT-FIN-031).")
        if not target:
            assign = f"{ID_PREFIX.get(str(form.get('doc_type') or ''), 'IT')}-{str(form.get('dept_owner') or '').strip()}-"
    existing = await _revision_target(request, ctx, target) if revising else None
    fallback: Mapping[str, Any] = {"knowledge_pack": ctx.active_pack} if mode == "new" else {}
    # 볼 수 없는 문서는 없는 문서와 하는 일이 같아야 함: 이으면 응답으로, 앞 판을 읽기만 해도 응답 시간으로 있는지가 드러남
    if revising and _can_see(ctx, existing):
        fallback = await request.app.state.lookup_previous(target)
    values = form_values(form)
    text, given = with_header(uploaded.text, values, assign and assign + "000", fallback=fallback)
    source = read_source(text)
    if source.parse_error:
        raise invalid([source.parse_error])
    errors, warnings = validate_source(source.meta, departments=request_pipe_departments(request))
    if errors:
        raise invalid(errors)
    meta = source.meta
    block = request_policy(request, "input_pii_policy").block_types  # 요청에 고정한 PIPE 스냅샷의 값
    pii_block, pii_warn = header_pii(meta, block)
    reason, reason_block, reason_warn = pii(str(form.get("reason") or ""), block)  # 감사에 넣기 전에 거름(16차 2절 #7)
    if pii_block or reason_block:
        where = "머리말 글 값" if pii_block else "업로드 사유"
        raise ApiError(400, "VALIDATION_FAILED", f"{where}에 {pii_phrase(block)}가 있습니다.",
                       {"issues": [*pii_block, *(f"DATA:PII_IN_REASON:{k}" for k in reason_block)]})
    # 예약(되살리기용 reservation_warnings)과 Job 이 같은 값을 갖도록 예약 전에 정규화
    warnings = normalize_warning_codes([*warnings, *pii_warn, *(f"WARN:PII_IN_REASON:{k}" for k in reason_warn)])
    if mode == "new_version" and meta["doc_id"] != target:
        raise invalid(["DATA:INVALID_VALUE:doc_id"], "고른 문서와 파일 머리말의 문서 ID 가 다릅니다.")
    intake, tid, uploader = request.app.state.intake, trace_id(request), str(ctx.user_id)
    policy = _workflow_policy(request)
    if not can_use_upload_mode(policy, ctx, mode):
        await _deny(request, ctx, {
            "via": "upload", "doc_id": None if assign else meta["doc_id"], "mode": mode,
            "http_status": 403, "reason": "role_required", "actor_role": ctx.role.lower(),
        })
        raise ApiError(403, "ROLE_REQUIRED", "이 역할은 해당 업로드 방식을 사용할 수 없습니다.")
    if not assign and not revising:  # 머리말 없는 개정은 위에서 조회함
        existing = await request.app.state.lookup_doc(meta["doc_id"])
    try:
        requires_review, accepted_scope = _check_access(ctx, mode, meta, existing, policy, source_format=source_format,
                                                         review_formats=formats.review)
    except _UploadDenied as e:
        await _deny(request, ctx, {
            "via": "upload", "doc_id": None if assign else meta["doc_id"], "mode": mode,
            "http_status": e.http_status, "reason": e.reason, "actor_role": ctx.role.lower(),
        })
        raise
    await enforce(request, ctx, "upload", tid)
    job_id, intake_id = str(uuid.uuid4()), str(uuid.uuid4())
    source_type = SOURCE_TYPE.get(meta["doc_type"], meta["doc_type"])
    reservation = Reservation(intake_id, source_type, warnings, requires_review=requires_review, accepted_scope=accepted_scope,
                              source_format=source_format)
    job = None
    try:
        async with intake.upload_session(job_id) as session:
            doc_id = await session.reserve(job_id, meta["doc_id"], uploader=uploader, new_doc=mode == "new", trace_id=tid,
                                           assign=assign, reservation=reservation)
            if assign:
                text, given = with_header(uploaded.text, values, doc_id, fallback=fallback)
            data = uploaded.stored(text, rewritten=bool(given))
            key = original_key(doc_id)
            sha = hashlib.sha256(data).hexdigest()
            await session.prepare_put(job_id, sha, len(data))
            try:
                ref = await put_raw(request.app.state, doc_id, data, uploaded_by=uploader, intake_id=intake_id, sha256=sha,
                                    source_format=source_format)
            except Exception as exc:
                if isinstance(exc, StorageError) and exc.definitive_put_failure:
                    await session.abandon(job_id, doc_id, "OPS:RAW_PUT_FAILED", tid)
                if isinstance(exc, RuntimeError):
                    raise
                raise ApiError(503, "SERVICE_UNAVAILABLE", "원본을 저장하지 못했습니다. 잠시 뒤 다시 올려 주세요.") from None
            job = Job(job_id, uploader, doc_id, ref.uri, ref.version_id, sha, intake_id,
                      warnings=warnings, trace_id=tid, requires_review=requires_review, source_format=source_format)
            detail = {"intake_id": intake_id, "doc_id": doc_id, "mode": mode, "object_key": key, "object_version": ref.version_id,
                      "sha256": sha, "reason": reason[:REASON_MAX], "warnings": len(warnings),
                      "requires_review": requires_review, "source_format": source_format, "trace_id": tid}
            await session.record_intake(job, source_type=source_type, detail=detail, ip=audit.client_ip(request))
    except (ApiError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError, RuntimeError):
        # A final COMMIT response can be lost. Verify the exact receipt once the session returns.
        confirmed = False
        if job is not None:
            with contextlib.suppress(*TRANSIENT):
                confirmed = await intake.confirmed(job)
        if not confirmed:
            raise
    base = f"/admin/v1/ingestion/uploads/{job.job_id}"
    return {"job_id": job.job_id, "status": job.status, "doc_id": doc_id, "status_url": base, "events_url": f"{base}/events",
            "warnings": job.warnings, "trace_id": tid}


async def _own_job(job_id: str, request: Request, ctx: Uploader) -> Job:
    """의존성이라 SSE 가 시작되기 전에 404 를 냄."""
    job = await request.app.state.intake.get(job_id)
    if not job or (ctx.role != "ADMIN" and job.uploader != str(ctx.user_id)):  # 남의 작업은 없는 것과 같음
        raise ApiError(404, "NOT_FOUND", "없는 작업입니다.")
    return job


OwnJob = Annotated[Job, Depends(_own_job)]


JOB_ERRORS = error_responses({  # 경로 인자(job_id 문자열)뿐이라 422 는 나올 수 없음(FastAPI 가 넣는 기본 422 는 main.create_app 에서 뺌)
    401: None,
    403: "ROLE_REQUIRED · ACCOUNT_PENDING · ACCOUNT_REJECTED · ACCOUNT_INACTIVE",
    404: "NOT_FOUND: 없는 job_id, 남의 job_id, 작업 결과 보관 기간(기본 90일, 회사 설정)이 지난 job_id",
    500: None, 503: None})
JOB_EVENTS_PATH = "/admin/v1/ingestion/uploads/{job_id}/events"
JOB_PATHS = ("/admin/v1/ingestion/uploads/{job_id}", JOB_EVENTS_PATH)


@router.get("/{job_id}", summary="진행 상태 조회(폴링)", responses=JOB_ERRORS)
async def job_status(job: OwnJob) -> JobView:
    return job.view()


# OpenAPI 3.1 확장에 표시할 SSE 한 건의 모양. data 는 조회(4.1)와 같은 본문의 JSON
SSE_ITEM = {"type": "object", "required": ["event", "data"], "properties": {
    "event": {"const": "status"},
    "data": {"type": "string", "contentMediaType": "application/json", "contentSchema": {"$ref": "#/components/schemas/JobView"}}}}


@router.get("/{job_id}/events", response_class=EventSourceResponse, summary="진행 상태 이벤트(SSE)", responses={
    200: {"description": "상태가 바뀔 때마다 `event: status` 와 접수 경고를 포함한 진행 상태 본문(`data:`). 끝 상태를 보낸 뒤 닫음",
          "content": {"text/event-stream": {"schema": _TEXT, "x-sse-event-schema": SSE_ITEM}},
          "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-cache"}},
                      "X-Accel-Buffering": {"schema": {"type": "string", "const": "no"}}}},
    # 오류는 스트림을 열기 전에 JSON 으로 나감(의존성 _own_job). 모델을 주면 이 라우트의 text/event-stream 으로 적혀 직접 씀
    **{k: {**{f: v[f] for f in ("description", "headers") if f in v},
           "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorBody"}}}} for k, v in JOB_ERRORS.items()}})
async def job_events(job: OwnJob, request: Request) -> AsyncIterator[ServerSentEvent]:
    """상태가 바뀔 때마다 `event: status`(본문은 조회와 같음), 끝 상태를 보내면 닫음.
    ponytail: 작업을 1초마다 다시 봄. 처리 작업이 다른 프로세스가 되어도(회신 뒤) 같은 조회로 됨."""
    last = None
    while True:
        view = job.view()
        if view != last:
            yield ServerSentEvent(event="status", data=view)
            last = view
        if job.status in FINAL or await request.is_disconnected():
            return
        cfg = getattr(request.app.state, "cfg", None)
        poll_s = POLL_S if POLL_S != DEFAULT_SSE_POLL_S else getattr(cfg, "sse_poll_s", POLL_S)
        await asyncio.sleep(poll_s)
        job = await request.app.state.intake.get(job.job_id) or job


LookupDoc = Callable[[str], Awaitable[DocInfo | None]]


def pg_lookup(pool) -> LookupDoc:
    """이미 있는 문서의 소관 부서·허용 부서·보안 등급·문서 유형·검수 대기 여부(PostgreSQL)."""
    async def lookup(doc_id: str) -> DocInfo | None:
        row = await pool.fetchrow(
            """
            SELECT d.dept_owner, d.allowed_depts, d.security_level, d.doc_type,
                   EXISTS (
                       SELECT 1 FROM document_version v
                       WHERE v.doc_id = d.doc_id AND v.version_status = 'pending_review'
                   ) AS has_pending_review
            FROM document d
            WHERE d.doc_id = $1
            """,
            doc_id,
        )
        return (
            DocInfo(
                row["dept_owner"],
                tuple(row["allowed_depts"]),
                row["security_level"],
                row["doc_type"],
                bool(row["has_pending_review"]),
            )
            if row
            else None
        )
    return lookup


def pg_previous(pool) -> Callable[[str], Awaitable[Mapping[str, Any]]]:
    """개정에서 이을 값(PostgreSQL). 볼 수 있다고 판정한 문서에만 부름.
    앞 판은 현행 판 → 마지막으로 게시됐던(archived) 판 → 가장 최근 판(한 번도 게시되지 않은 문서).
    되돌리기 · 되살리기는 옛 번호의 판을 다시 게시하므로 번호가 아니라 그 판의 작업이 끝난 시각으로 고름."""
    # shortcut: 작업 결과가 보관 기간이 지나 지워지면 번호가 가장 큰 archived 판을 고름, 게시 시각을 판에 기록하게 되면 바꿈
    async def previous(doc_id: str) -> Mapping[str, Any]:
        row = await pool.fetchrow(
            """
            SELECT d.doc_id, d.title, d.doc_type, d.source_tier, d.knowledge_pack, d.dept_owner, d.allowed_depts, v.raw_markdown,
                   v.version_status IN ('active', 'archived') AS published
            FROM document d
            JOIN document_version v ON v.doc_id = d.doc_id
            WHERE d.doc_id = $1
            ORDER BY v.version_id IS NOT DISTINCT FROM d.current_version_id DESC, v.version_status = 'archived' DESC,
                     (SELECT max(r.finished_at) FROM pipeline_job_result r
                      WHERE r.doc_lineage_key = d.doc_id AND r.version_id = v.version_id AND r.outcome = 'done') DESC NULLS LAST,
                     fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
            LIMIT 1
            """,
            doc_id,
        )
        return kept_values(row, row["raw_markdown"], published=row["published"]) if row else {}
    return previous
