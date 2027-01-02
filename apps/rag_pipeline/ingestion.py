"""통합 적재 API(약속서 03E v0.2, 재설계 v0.6 2.1, 14·15·16차 회신, pipeline.md §3): 권한 → 입력 검사 → 작업 예약 → 원본 저장 →
접수 확정 → `202`, 진행 상태.

v2.2 세 표(16차 3절): 작업 `pipeline_job` 을 `reserved` 로 먼저 넣고, S3 에 저장한 뒤 한 트랜잭션에 접수 기록 `document_intake` +
작업 `pending` + 감사 `doc_upload`(DB 계정 `rag_pipeline`). 확정된 S3 실패는 포기하며 저장 여부가 불명확하면 대조용 예약을 남깁니다.

반영(정제·마스킹·청크 분할·임베딩·게시)은 문서 처리 작업이 뒤에서 합니다. 여기서는 받기만 합니다.
"""
import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import asdict
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException

from rag_pipeline import version_original
from rag_pipeline.builder_upload import BUILDER, Rule, check_publishing, read_publishing, replaces_notices
from rag_pipeline.config import DEFAULT_S3_IO_TIMEOUT_S, DEFAULT_SSE_POLL_S
from rag_pipeline.document_lookup import DocInfo, pg_lookup, pg_previous  # noqa: F401
from rag_pipeline.intake_store import Job, PgIntake, Reservation, S3_IO_TIMEOUT_S
from rag_pipeline.job_without_document import without_document
from rag_pipeline.settings_snapshot import request_pipe_departments
from rag_pipeline.storage import UploadReservation, VersionRef
from rag_pipeline.take_in import Arrival, take_in
from rag_pipeline.server_check import ORIGINAL
from rag_pipeline.upload_docs import EVENTS_RESPONSES, JOB_ERRORS, ORIGINAL_RESPONSES, UPLOAD_BODY, UPLOAD_RESPONSES, Accepted, JobView
from rag_pipeline.upload_file import read_upload, upload_format
from rag_pipeline.warning_codes import normalize_warning_codes
from rag_shared import audit
from rag_shared.auth_context import AuthContext, current_auth_context, repin_settings_snapshot, require_active
from rag_shared.cleanse import reason_pii as pii
from rag_shared.current_version import quarter  # noqa: F401
from rag_shared.errors import NOT_ALLOWED, UNAVAILABLE_MESSAGE, ApiError
from rag_shared.policy.document_view import Reader, can_view, can_view_doc_and_version
from rag_shared.policy.permission import UPLOADS, Action, Granted, granted, permitted
from rag_shared.policy.version_access import DocAccess
from rag_shared.policy.who import has_role
from rag_shared.policy_settings import request_features, request_policy, request_reader
from rag_shared.policy_settings.input_pii_policy import pii_phrase
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.processing import read_source
from rag_shared.rate_limits import check_upload_context, enforce
from rag_shared.source_check import DOC_ID, FORM_DOC_ID, is_doc_id, security_level, validate_source
from rag_shared.source_header import invalid, number_prefix, trial_number, with_header, write_replaces
from rag_shared.upload_formats import FORMATS
from rag_shared.version_lookup import Unseen, not_found
from rag_shared.view_audit import denial_detail
from rag_shared.workflow_policy import evaluate_upload, upload_review_policy  # 요청에 고정한 스냅샷의 값

SOURCE_TYPE = {"benchmark_reference": "benchmark"}  # 접수 기록 source_type ← 문서 종류. 나머지는 같은 이름(15차 2절 5번)
# 업로드 사유의 개인정보(16차 2절 #7): 막을 종류는 입구에서 400, 나머지는 가린 값만 감사(doc_upload)에 남김. 머리말의 것은 본문처럼 워커가 검수로 보냄(`document_pii`)
FINAL = frozenset({"published", "pending_review", "rejected", "skipped", "failed"})
REASON_MAX = 200  # 업로드 사유는 이벤트 로그에만, 이 길이까지(pipeline.md §9)
POLL_S = DEFAULT_SSE_POLL_S  # 진행 상태 이벤트가 작업을 다시 보는 간격(화면 폴링과 같은 1초, 12차 회신 안건 3)

router = APIRouter(prefix="/admin/v1/ingestion/uploads")


def trace_id(request: Request) -> str:
    """요청마다 하나. 관리 기능과 같은 `adm-` 접두사(약속서 00 의 접두사 규칙, `/admin/v1`). 오류 본문과 `doc_upload` 가 같은 값을 씀."""
    if not hasattr(request.state, "trace_id"):
        request.state.trace_id = f"adm-{uuid.uuid4().hex}"
    return request.state.trace_id


async def put_raw(state, doc_id: str, data: bytes, reservation: UploadReservation) -> VersionRef:
    """원천 저장소에 사전 확정한 SHA-256 과 원본을 저장해 주소·판 ID 를 받습니다.
    메타데이터는 대조가 빠진 접수를 되살릴 때 쓰는 `intake_id`·`uploaded_by` 만(16차 2절 #7, 사유는 감사에만, pipeline.md §9)."""
    timeout_s = S3_IO_TIMEOUT_S if S3_IO_TIMEOUT_S != DEFAULT_S3_IO_TIMEOUT_S else getattr(state.cfg, "s3_io_timeout_s", S3_IO_TIMEOUT_S)
    return await version_original.run_store(state, timeout_s, lambda: state.original_store.put_version(doc_id, reservation, data, reservation.sha256))


def _require_store(request: Request) -> None:
    """원본 저장소가 죽은 것을 알면 바로 끝냄: 읽고 쓰는 상한까지 기다리지 않게."""
    states = getattr(request.app.state, "servers", None)
    if states is not None and not states.alive(ORIGINAL):
        raise ApiError(503, "SERVICE_UNAVAILABLE", UNAVAILABLE_MESSAGE)


class _UploadDenied(ApiError):
    """문서 접근 거부의 감사 사유는 HTTP 오류 본문에 노출하지 않습니다."""

    def __init__(self, status: int, code: str, message: str,
                 reason: Literal["dept_forbidden", "grade_a_denied", "not_found", "role_required"]):
        super().__init__(status, code, message)
        self.reason = reason


def _can_see(who: Reader, existing: DocInfo | None) -> bool:
    """이 요청자에게 있는 문서인지."""
    return existing is not None and can_view(who.view, asdict(existing))


def _check_unchanged(meta: dict[str, Any], level: str, existing: DocInfo) -> None:
    """새 판은 소관 부서와 열람 값을 바꾸지 못함(관리자도). 소관 부서(15차 2절 3번) · 열람 값(16차 4절 #8)은 관리 화면에서 먼저 바꿈.
    `level` 은 적지 않은 등급을 문서 값으로 채운 것(워커가 문서 값으로 씀)."""
    changed = []
    if meta["dept_owner"] != existing.dept_owner:
        changed.append("DATA:DEPT_OWNER_CHANGED")
    if set(meta["allowed_depts"]) != set(existing.allowed_depts) or level != existing.security_level:
        changed.append("DATA:ACL_CHANGED")
    if changed:  # 소관 부서만이면 전과 같은 문구
        what = "·".join({"DATA:DEPT_OWNER_CHANGED": "소관 부서", "DATA:ACL_CHANGED": "열람 값"}[c] for c in changed)
        raise invalid(changed, f"{what}{'를' if what.endswith('부서') else '을'} 바꾸려면 관리 화면에서 먼저 바꾼 뒤 올립니다.")


def _check_access(
    who: Reader,
    mode: str,
    meta: dict[str, Any],
    existing: DocInfo | None,
    policy: UploadReviewPermissions,
) -> tuple[bool, dict[str, Any]]:
    """409·404·403·422 및 검수 필요 여부(requires_review) · 접수 범위.
    볼 수 없는 문서의 새 버전은 404(존재를 알리지 않음, 약속서 00 4.2)이고, 막은 까닭은 감사에만 남음(16차 93줄).
    문서 ID 는 겹칠 수 없어 새 문서의 409 는 볼 수 없어도 냄(단, 소관 부서 말고도 규칙에 없으면 403 이 먼저).
    정책 판정과 새 판의 소관 부서 · 열람 값 불변 검사를 거쳐 `requires_review` 와 접수 때 확정한 열람 범위
    (`security_level` · `allowed_depts`, 등급을 적지 않은 새 판은 그때 문서 등급)를 돌려줍니다. 워커는 이 범위보다 넓게 게시하지 않음."""
    now = existing if mode == "new_version" else None
    if mode == "new_version" and now is None:
        raise _UploadDenied(404, "NOT_FOUND", "없는 문서입니다.", "not_found")
    level = security_level(meta, now and now.security_level)
    answer = evaluate_upload(policy, granted(who, policy.rules), {**meta, "security_level": level}, now and asdict(now))
    if answer.hidden:  # 없는 문서와 같은 답. 까닭은 감사에만
        raise _UploadDenied(404, "NOT_FOUND", "없는 문서입니다.", answer.refused)
    if mode == "new" and existing and answer.refused != "role_required":
        raise ApiError(409, "CONFLICT", "이미 있는 문서 ID 입니다.")
    if answer.refused:
        raise _UploadDenied(403, "ROLE_REQUIRED", NOT_ALLOWED, answer.refused)
    if now is not None:  # 권한을 먼저 봄: 남의 부서 문서면 422 가 아니라 403
        _check_unchanged(meta, level, now)
    if answer.waiting:
        raise ApiError(409, "CONFLICT", "이미 검수 대기 중인 판이 있습니다. 기존 검수 처리 후 다시 올려 주세요.")
    return answer.requires_review, {"security_level": level, "allowed_depts": list(meta["allowed_depts"])}


def _granted(request: Request, who: Reader) -> Granted:
    return granted(who, upload_review_policy(request).rules)


async def _uploader(request: Request, ctx: Annotated[AuthContext, Depends(require_active)]) -> AuthContext:
    if not permitted(_granted(request, request_reader(request, ctx)), *UPLOADS.values()):
        raise ApiError(403, "ROLE_REQUIRED", NOT_ALLOWED)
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


async def _revision_target(request: Request, who: Reader, doc_id: str) -> DocInfo | None:
    """개정의 대상 문서. 새 판을 올릴 수 없는 사람과 문서 ID 가 아닌 글은 조회하지 않음(뒤의 검사가 지금 응답으로 거부)."""
    if not permitted(_granted(request, who), Action.UPLOAD_VERSION) or not DOC_ID.fullmatch(doc_id):
        return None
    return await request.app.state.lookup_doc(doc_id)


@router.post("", status_code=202, summary="문서 올리기", openapi_extra=UPLOAD_BODY, responses=UPLOAD_RESPONSES)
async def upload(request: Request, ctx: Annotated[AuthContext, Depends(_upload_role)]) -> Accepted:
    """multipart: `file`(설정 `upload_formats.allowed`), `mode`(new|new_version), `doc_id`, `reason`, 머리말 없는 파일의 화면 입력(`source_header.FORM_KEYS`)."""
    _require_store(request)  # 파일을 다 받은 뒤에 실패하지 않게
    form = await request.form()
    file, mode, target = form.get("file"), form.get("mode"), str(form.get("doc_id") or "").strip()
    source_format = upload_format(file, request_policy(request, "upload_formats").allowed)
    if mode not in ("new", "new_version"):
        raise invalid(["DATA:INVALID_VALUE:mode"])
    if mode == "new_version" and not target:
        raise invalid(["DATA:MISSING_FIELD:doc_id"])
    publishing = read_publishing(form, request_policy(request, "builder_limits").sources_max_items)
    uploaded = await read_upload(file, source_format)
    formed = not uploaded.text.startswith("---")  # 머리말 없는 파일
    assign = None  # 머리말 없는 새 문서에 문서 ID 가 없으면 서버가 매김(명세 v0.5 2절). 검사는 임시 번호로 하고 예약 때 번호를 정함
    if mode == "new" and formed:
        if target and not FORM_DOC_ID.fullmatch(target):
            raise invalid(["DATA:INVALID_VALUE:doc_id"], "문서 ID 형식이 아닙니다(예: IT-FIN-031).")
        if not target:
            assign = number_prefix(form)
    who = request_reader(request, ctx)
    existing = await _revision_target(request, who, target) if mode == "new_version" else None
    fallback: Mapping[str, Any] = {"knowledge_pack": ctx.active_pack} if mode == "new" else {}
    # 볼 수 없는 문서는 없는 문서와 하는 일이 같아야 함: 이으면 응답으로, 앞 판을 읽기만 해도 응답 시간으로 있는지가 드러남
    if _can_see(who, existing):
        # 머리말이 있으면 적지 않은 허용 부서만 문서의 지금 값으로(16차 4절 #8). 등급은 `_check_access` 와 워커가 문서 값으로 채움
        fallback = await request.app.state.lookup_previous(target) if formed else {"allowed_depts": list(existing.allowed_depts)}
    values = form_values(form)
    text, given = with_header(uploaded.text, values, assign and trial_number(assign), fallback=fallback)
    source = read_source(text)
    if source.parse_error:
        raise invalid([source.parse_error])
    had = existing.allowed_depts if _can_see(who, existing) else ()
    errors, warnings = validate_source(source.meta, departments=request_pipe_departments(request), had=had)
    if errors:
        raise invalid(errors)
    meta = source.meta
    policy = request_policy(request, "input_pii_policy")  # 요청에 고정한 PIPE 스냅샷의 값
    reason, reason_block, reason_warn = pii(str(form.get("reason") or ""), policy.block_types, policy.hides)  # 감사에 넣기 전에 거름(16차 2절 #7)
    if reason_block:
        raise ApiError(400, "VALIDATION_FAILED", f"업로드 사유에 {pii_phrase(policy.block_types)}가 있습니다.", {"issues": [f"DATA:PII_IN_REASON:{k}" for k in reason_block]})
    # 예약(되살리기용 reservation_warnings)과 Job 이 같은 값을 갖도록 예약 전에 정규화
    warnings = normalize_warning_codes([*warnings, *(f"WARN:PII_IN_REASON:{k}" for k in reason_warn)])
    if mode == "new_version" and meta["doc_id"] != target:
        raise invalid(["DATA:INVALID_VALUE:doc_id"], "고른 문서와 파일 머리말의 문서 ID 가 다릅니다.")
    intake, tid, uploader = request.app.state.intake, trace_id(request), str(ctx.user_id)
    if not permitted(_granted(request, who), UPLOADS[mode]):
        await _deny(request, ctx, {
            "via": "upload", "doc_id": None if assign else meta["doc_id"], "mode": mode,
            "http_status": 403, "reason": "role_required", "actor_role": ctx.role.lower(),
        })
        raise ApiError(403, "ROLE_REQUIRED", NOT_ALLOWED)
    if mode == "new" and not assign:  # 개정은 위에서 조회함
        existing = await request.app.state.lookup_doc(meta["doc_id"])
    try:
        requires_review, accepted_scope = _check_access(who, mode, meta, existing, upload_review_policy(request))
    except _UploadDenied as e:
        await _deny(request, ctx, {
            "via": "upload", "doc_id": None if assign else meta["doc_id"], "mode": mode,
            "http_status": e.http_status, "reason": e.reason, "actor_role": ctx.role.lower(),
        })
        raise
    await enforce(request, ctx, "upload", tid)  # 근거를 보기 전에: 막은 근거마다 감사 한 줄이 남음
    if publishing is not None:
        await check_publishing(publishing, Rule(None if assign else meta["doc_id"], meta["doc_type"], accepted_scope, who.view), request.app.state.lookup_doc,
                               lambda detail: _deny(request, ctx, {**detail, "mode": mode, "actor_role": ctx.role.lower()}))
    source_type = BUILDER if publishing is not None else SOURCE_TYPE.get(meta["doc_type"], meta["doc_type"])
    replaces = publishing and publishing.replaces_doc_id

    def content(doc_id: str) -> bytes:
        numbered, written = with_header(uploaded.text, values, doc_id, fallback=fallback) if assign else (text, given)
        return uploaded.stored(write_replaces(numbered, replaces) if replaces else numbered, rewritten=bool(written or replaces))
    job = await take_in(intake, lambda *stored: put_raw(request.app.state, *stored), Arrival(
        meta["doc_id"], assign, mode == "new", uploader, tid,
        Reservation(str(uuid.uuid4()), source_type, warnings, requires_review=requires_review, accepted_scope=accepted_scope,
                    source_format=source_format, uploader_view=who.reads,
                    stated={"mode": mode, **(publishing.detail() if publishing is not None else {})},
                    accepted_role=ctx.role.lower(),
                    accepted_doc_type=existing.doc_type if mode == "new_version" else None),
        {"reason": reason[:REASON_MAX]}, audit.client_ip(request)), content)
    base = f"/admin/v1/ingestion/uploads/{job.job_id}"
    return {"job_id": job.job_id, "status": job.status, "doc_id": job.doc_id, "status_url": base, "events_url": f"{base}/events",
            "warnings": job.warnings, "trace_id": tid}


async def _job_viewer(request: Request, ctx: Annotated[AuthContext, Depends(require_active)]) -> AuthContext:
    """작업을 읽기 전의 문: 올릴 수 있거나 `view_uploads` 를 받은 사람. 작업이 있는지와 상관없이 같은 403."""
    return ctx if request_features(request, ctx).may("view_uploads") else await _uploader(request, ctx)


JobViewer = Annotated[AuthContext, Depends(_job_viewer)]


def _can_see_job(who: Reader, doc: DocInfo | None, job: Job) -> bool:
    """작업의 문서 정보를 열어 줄지: 생성된 판이 있으면 문서와 판 머리말을 둘 다 볼 수 있어야 함."""
    if doc is None:
        return False
    if job.version_id is not None:
        return can_view_doc_and_version(who.view, asdict(doc), job.version_head)
    return can_view(who.view, asdict(doc))


async def _with_replaces(request: Request, ctx: AuthContext, job: Job, view: dict[str, Any]) -> dict[str, Any]:
    if job.replaces_doc_id is not None and view["status"] == "published":
        notices = await replaces_notices(job.doc_id, job.replaces_doc_id, request_reader(request, ctx).view, request.app.state.lookup_doc)
        view["warnings"] = [*view["warnings"], *notices]
    return view


async def _job_view(request: Request, ctx: AuthContext, job: Job) -> dict[str, Any] | None:
    """진행 상태 본문. 볼 수 없는 작업이면 None. 문서 행은 한 본문에 많아야 한 번만 읽고,
    반려 사유는 올린 본인이 그 문서와 반려 판 머리말을 지금도 둘 다 볼 수 있을 때만 읽음(업로드 명세 4.1)."""
    uid = str(ctx.user_id)
    is_uploader = job.uploader == uid
    if is_uploader or has_role(ctx):
        view = job.view(uid)
        if is_uploader and job.status == "rejected":
            doc = await request.app.state.lookup_doc(job.doc_id)
            visible = doc is not None and can_view_doc_and_version(request_reader(request, ctx).view, asdict(doc), job.version_head)
            view["reject_reason"] = await request.app.state.intake.reject_reason(job) if visible else None
        return await _with_replaces(request, ctx, job, view)
    depts = request_features(request, ctx).depts("view_uploads")
    if not depts:
        return None
    doc = await request.app.state.lookup_doc(job.doc_id)
    owner = doc.dept_owner if doc else None
    if depts != "all" and owner not in depts:
        return None
    view = job.view(uid)
    if _can_see_job(request_reader(request, ctx), doc, job):
        return await _with_replaces(request, ctx, job, view)
    return without_document(view)


async def _opened_job(job_id: str, request: Request, ctx: JobViewer) -> tuple[Job, dict[str, Any]]:
    """작업과 그 첫 본문. 의존성이라 SSE 가 시작되기 전에 404 를 냄. 볼 수 없는 작업은 없는 작업과 같은 답."""
    job = await request.app.state.intake.get(job_id)
    view = job and await _job_view(request, ctx, job)
    if not view:
        raise ApiError(404, "NOT_FOUND", "없는 작업입니다.")
    return job, view


OpenedJob = Annotated[tuple[Job, dict[str, Any]], Depends(_opened_job)]
JOB_EVENTS_PATH = "/admin/v1/ingestion/uploads/{job_id}/events"
JOB_PATHS = ("/admin/v1/ingestion/uploads/{job_id}", JOB_EVENTS_PATH)


@router.get("/{job_id}", summary="진행 상태 조회(폴링)", responses=JOB_ERRORS)
async def job_status(opened: OpenedJob) -> JobView:
    return opened[1]


async def _next_event(job_id: str, request: Request) -> tuple[Job, dict[str, Any]] | None:
    """열린 SSE 의 다음 이벤트: 설정 스냅샷 재고정 → 폴링과 같은 계정 · 권한 관문 → `_opened_job`. 막히거나 사라지면 None."""
    repin_settings_snapshot(request)
    try:
        ctx = await _job_viewer(request, await require_active(await current_auth_context(request)))
        return await _opened_job(job_id, request, ctx)
    except (ApiError, HTTPException):
        return None


@router.get("/{job_id}/events", response_class=EventSourceResponse, summary="진행 상태 이벤트(SSE)", responses=EVENTS_RESPONSES)
async def job_events(opened: OpenedJob, request: Request) -> AsyncIterator[ServerSentEvent]:
    """상태가 바뀔 때마다 `event: status`(본문은 조회와 같음), 끝 상태를 보내거나 그 사이 작업을 볼 수 없게 되면 닫음.
    ponytail: 작업을 1초마다 다시 봄. 처리 작업이 다른 프로세스가 되어도(회신 뒤) 같은 조회로 됨."""
    (job, view), last = opened, None
    while view:
        if view != last:
            yield ServerSentEvent(event="status", data=view)
            last = view
        if job.status in FINAL or await request.is_disconnected():
            return
        cfg = getattr(request.app.state, "cfg", None)
        poll_s = POLL_S if POLL_S != DEFAULT_SSE_POLL_S else getattr(cfg, "sse_poll_s", POLL_S)
        await asyncio.sleep(poll_s)
        nxt = await _next_event(job.job_id, request)
        if nxt is None:
            return
        job, view = nxt


@router.get("/{doc_id}/versions/{version_id}/original", summary="반려된 판의 원본 받기", response_class=Response, responses=ORIGINAL_RESPONSES)
async def rejected_original(request: Request, doc_id: str, version_id: UUID, ctx: Annotated[AuthContext, Depends(require_active)]) -> Response:
    """그 판을 올린 사람과 검수할 수 있는 사람. 바뀐 글 받기와 같은 판정이고, 원문 보기와 같은 호출 한도."""
    tid, state, ip = trace_id(request), request.app.state, audit.client_ip(request)
    await enforce(request, ctx, "document", tid)
    if not is_doc_id(doc_id):
        raise not_found()
    reader = request_reader(request, ctx)
    who = DocAccess(reader, granted(reader, request_policy(request, "document_permissions").rules), granted(reader, upload_review_policy(request).review_rules))
    try:
        opened, receipt = await version_original.find(state.pool, who, doc_id, version_id)
    except Unseen as e:
        await state.intake.acl_denied(ctx.user_id, denial_detail(ctx, doc_id, version_original.VIA, e.reason, tid), ip, tid)
        raise not_found() from None
    _require_store(request)
    source_format, file = await version_original.read(state.original_store, receipt, state.cfg.s3_io_timeout_s, getattr(state, "servers", None))
    await version_original.record_view(state.pool, ctx.user_id, opened.detail(ctx, tid), ip)
    return Response(file, media_type=FORMATS[source_format].media_type, headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'attachment; filename="{doc_id}_{opened.doc_version}.{source_format}"'})
