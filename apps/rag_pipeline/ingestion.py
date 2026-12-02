"""통합 적재 API(약속서 03E v0.1, 재설계 v0.6 2.1): 권한 → 입력 검사 → 원본 저장 → 접수 기록 → `202`, 진행 상태.

반영(정제·마스킹·청크 분할·임베딩·게시)은 문서 처리 작업이 뒤에서 합니다. 여기서는 받기만 합니다.
"""
import asyncio
import base64
import contextlib
import hashlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from starlette.datastructures import UploadFile

from rag_shared.auth_context import AuthContext, require_active
from rag_shared.current_version import KST
from rag_shared.errors import ApiError
from rag_shared.processing import read_source
from rag_shared.source_check import validate_source
from rag_shared.version_header import FRONTMATTER, INT_TEXT, parse_source

# 본문 크기 상한(파일 + 화면 입력). 받는 도중에 끊고 413. 라우트를 정의할 때 정해져 상수(서버의 본문 상한과 같은 방식).
# ponytail: 2MiB 는 정제본 가장 큰 문서(수십 KiB)의 넉넉한 배수. 약속서 03E 6절 "파일 크기 상한"이 정해지면 그 값으로
MAX_UPLOAD_BYTES = 2 * 1024 * 1024
UPLOADERS = ("ADMIN", "DEPT_MANAGER")  # 11차 회신 3번
# 머리말이 없을 때 머리말 대신 받는 화면 입력(경계 계약 5.4). 이 순서로 머리말을 씀
FORM_KEYS = ("doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name", "dept_owner",
             "allowed_depts", "security_level", "effective_from", "effective_to")
PREFIX = {"standard_template": "standard/", "benchmark_reference": "benchmark/"}  # 원천 버킷 접두사(재설계 v0.6 2.1 표)
FINAL = frozenset({"published", "pending_review", "skipped", "failed"})
POLL_S = 1.0  # 진행 상태 이벤트가 작업을 다시 보는 간격(화면 폴링과 같은 1초, 12차 회신 안건 3)

router = APIRouter(prefix="/admin/v1/ingestion/uploads")


@dataclass(frozen=True)
class DocInfo:
    """이미 있는 문서의 권한 판정에 쓰는 값."""
    dept_owner: str
    allowed_depts: tuple[str, ...]


@dataclass
class Job:
    job_id: str
    uploader: str
    doc_id: str
    object_key: str
    object_version: str | None  # 원천 버킷의 객체 버전(versionId). 버전 관리를 끈 저장소면 None
    sha256: str
    status: str = "accepted"
    doc_version: str | None = None
    version_id: str | None = None
    queue_position: int | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    accepted_at: str = field(default_factory=lambda: datetime.now(KST).isoformat())  # 밖으로 내는 시각은 한국 시간 +09:00(api/common.md 5절)
    finished_at: str | None = None

    def view(self) -> dict[str, Any]:
        """약속서 03E 4.1 의 필드. 원천 위치·체크섬·올린 사람은 내보내지 않음."""
        out = asdict(self)
        for k in ("uploader", "object_key", "object_version", "sha256"):
            del out[k]
        return out


class MemoryIntake:
    """접수 기록(`record_intake`)과 작업 조회.
    ponytail: 메모리. 재시작하면 작업을 잃고(원본은 버킷에 남아 일치 점검이 다시 넣음, 재설계 v0.6 2.4), 프로세스 하나만.
    파이프라인 구성 덜어내기 회신 뒤 몸통만 바꿈(Delta 쓰기 큐 / PostgreSQL 테이블 한 행, 계획 C.5)."""

    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        # 기존 문서 확인 → 저장 → 접수를 한 줄로. 처리 전의 새 문서를 다른 업로드가 같은 키로 덮지 못하게.
        # ponytail: 프로세스 하나의 전역 잠금(업로드 저장 시간만큼 줄 섬). 여러 프로세스가 되면 접수 테이블의 유일 제약으로
        self.lock = asyncio.Lock()

    async def pending_new(self, doc_id: str) -> bool:
        """아직 끝나지 않은 같은 문서 ID 의 접수가 있음(처리 작업이 문서 표에 넣기 전의 새 문서)."""
        return any(j.doc_id == doc_id and j.status not in FINAL for j in self.jobs.values())

    async def record_intake(self, job: Job) -> None:
        self.jobs[job.job_id] = job

    async def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)


def _invalid(issues: list[str], message: str = "입력·머리말 검사에 걸렸습니다.") -> ApiError:
    return ApiError(422, "VALIDATION_FAILED", message, {"issues": issues})


def _line(key: str, value: Any) -> str:
    """`parse_source` 가 읽는 한 줄. 목록은 `[a, b]`, 정수는 그대로, 그 밖은 큰따옴표."""
    if isinstance(value, list):
        return f"{key}: [{', '.join(value)}]"
    return f"{key}: {value}" if isinstance(value, int) else f'{key}: "{value}"'


def _form_meta(form) -> dict[str, Any]:
    """화면 입력 → 머리말 값. 빈 값은 뺌. 허용 부서는 여러 번 보내거나 쉼표로 이음."""
    meta: dict[str, Any] = {}
    for key in FORM_KEYS:
        if key == "allowed_depts":
            value: Any = [d.strip() for v in form.getlist(key) for d in str(v).split(",") if d.strip()]
        else:
            value = str(form.get(key) or "").strip()
            if key == "source_tier" and INT_TEXT.fullmatch(value):  # 머리말 읽기와 같은 판정(`isdigit` 은 "²" 도 참)
                with contextlib.suppress(ValueError):  # 정수 변환 상한(4,300자리)을 넘는 숫자는 문자열로 남겨 검사가 값 오류로 돌려줌
                    value = int(value)
        if value not in ("", []):
            meta[key] = value
    return meta


def _parse(text: str) -> dict[str, Any]:
    """`parse_source` 의 ValueError 를 `read_source` 와 같이 422 `DATA:FRONTMATTER_PARSE` 로."""
    try:
        return parse_source(text)[0]
    except ValueError:
        raise _invalid(["DATA:FRONTMATTER_PARSE"], "머리말을 읽을 수 없습니다.") from None


def _with_header(text: str, form) -> tuple[str, dict[str, Any]]:
    """(저장할 글, 머리말에 써 넣은 값). 머리말이 있으면 화면 입력은 `effective_to`(와 새 버전의 대상 `doc_id`)만, 없으면 화면 입력으로 머리말을 씀.
    쓴 머리말을 다시 읽어 값이 같지 않으면(큰따옴표·쉼표·줄바꿈이 든 값) 받지 않음."""
    given = _form_meta(form)
    m = FRONTMATTER.match(text)
    if not m and text.startswith("---"):  # 머리말을 열고 닫지 않음: 머리말을 덧씌우지 않고 돌려보냄(read_source 와 같은 판정)
        raise _invalid(["DATA:FRONTMATTER_PARSE"], "머리말을 읽을 수 없습니다.")
    if m:
        extra = sorted(set(given) - {"effective_to", "doc_id"})  # doc_id 는 새 버전의 대상(머리말과 같은지 따로 봄)
        if extra:
            raise _invalid([f"DATA:INVALID_VALUE:{k}" for k in extra], "머리말이 있는 파일에는 화면 입력을 보내지 않습니다.")
        given = {k: v for k, v in given.items() if k == "effective_to"}
        if not given:
            return text, {}
        current = _parse(text).get("effective_to")
        if current not in ("", None, given["effective_to"]):
            raise _invalid(["DATA:INVALID_VALUE:effective_to"], "머리말의 효력 종료일과 화면 입력이 다릅니다.")
        text = text[:m.end(1)] + "\n" + _line("effective_to", given["effective_to"]) + text[m.end(1):]
    else:
        text = "---\n" + "\n".join(_line(k, v) for k, v in given.items()) + "\n---\n" + text
    parsed = _parse(text)
    if bad := [k for k, v in given.items() if parsed.get(k) != v]:
        raise _invalid([f"DATA:INVALID_VALUE:{k}" for k in bad])
    return text, given


def _object_key(meta: dict[str, Any]) -> str:
    return f"{PREFIX.get(meta['doc_type'], '')}{meta['doc_id']}.md"


async def put_raw(state, key: str, data: bytes, *, uploader: str, reason: str) -> tuple[str | None, str]:
    """원천 버킷에 원본 저장 → (객체 버전, SHA-256 hex). 저장소가 체크섬을 맞춰 보고 틀리면 거부함.
    객체 메타데이터는 ASCII 만 되므로 까닭은 퍼센트 인코딩."""
    digest = hashlib.sha256(data)
    kw: dict[str, Any] = {"Bucket": state.cfg.raw_bucket, "Key": key, "Body": data, "ContentType": "text/markdown; charset=utf-8",
                          "ChecksumSHA256": base64.b64encode(digest.digest()).decode(),
                          "Metadata": {"uploader": uploader, "reason": quote(reason, safe="")}}
    if state.cfg.kms_key_id:  # 운영 S3: 버킷 정책이 이 키의 SSE-KMS 가 아닌 업로드를 거부(재설계 v0.6 2.1 표). RustFS 시험은 없음
        kw |= {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": state.cfg.kms_key_id}
    res = await asyncio.to_thread(state.s3.put_object, **kw)
    return res.get("VersionId"), digest.hexdigest()


def _check_access(ctx: AuthContext, mode: str, meta: dict[str, Any], existing: DocInfo | None) -> None:
    """409·404·403. 부서 관리자는 소관 부서가 자기 부서인 문서만(새 버전은 기존 문서와 새 머리말 둘 다).
    볼 수 없는 문서의 새 버전은 404(존재를 알리지 않음, 약속서 00 4.2). 문서 ID 는 겹칠 수 없어 새 문서의 409 는 볼 수 없어도 냄."""
    if mode == "new" and existing:
        raise ApiError(409, "CONFLICT", "이미 있는 문서 ID 입니다.")
    if ctx.role == "ADMIN":
        if mode == "new_version" and not existing:
            raise ApiError(404, "NOT_FOUND", "없는 문서입니다.")
        return
    if mode == "new_version":
        sees = {ctx.dept_code, *ctx.extra_depts, "ALL_EMP", "PUBLIC"}
        if not existing or not sees & set(existing.allowed_depts):
            raise ApiError(404, "NOT_FOUND", "없는 문서입니다.")
        if existing.dept_owner != ctx.dept_code:
            raise ApiError(403, "ROLE_REQUIRED", "자기 부서 문서만 올릴 수 있습니다.")
    if meta["dept_owner"] != ctx.dept_code:
        raise ApiError(403, "ROLE_REQUIRED", "자기 부서 문서만 올릴 수 있습니다.")


async def _uploader(ctx: Annotated[AuthContext, Depends(require_active)]) -> AuthContext:
    if ctx.role not in UPLOADERS:
        raise ApiError(403, "ROLE_REQUIRED", "관리자·부서 관리자만 문서를 올릴 수 있습니다.")
    return ctx


Uploader = Annotated[AuthContext, Depends(_uploader)]


@router.post("", status_code=202, max_body_size=MAX_UPLOAD_BYTES)
async def upload(request: Request, ctx: Uploader) -> dict[str, Any]:
    """multipart: `file`(.md, UTF-8), `mode`(new|new_version), `doc_id`, `reason`, 머리말 없는 파일의 화면 입력(FORM_KEYS)."""
    form = await request.form()
    file, mode, target = form.get("file"), form.get("mode"), str(form.get("doc_id") or "").strip()
    if not isinstance(file, UploadFile) or PurePosixPath(file.filename or "").suffix.lower() != ".md":
        raise _invalid(["DATA:INVALID_VALUE:file"], "Markdown(.md) 파일 하나를 올립니다.")
    if mode not in ("new", "new_version"):
        raise _invalid(["DATA:INVALID_VALUE:mode"])
    if mode == "new_version" and not target:
        raise _invalid(["DATA:MISSING_FIELD:doc_id"])
    try:
        text = (await file.read()).decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        raise _invalid(["DATA:INVALID_VALUE:file"], "UTF-8 이 아닌 파일입니다.") from None
    text, given = _with_header(text, form)
    source = read_source(text)
    if source.parse_error:
        raise _invalid([source.parse_error])
    errors, warnings = validate_source(source.meta, departments=request.app.state.departments)
    if errors:
        raise _invalid(errors)
    meta = source.meta
    if mode == "new_version" and meta["doc_id"] != target:
        raise _invalid(["DATA:INVALID_VALUE:doc_id"], "고른 문서와 파일 머리말의 문서 ID 가 다릅니다.")
    data = text.encode("utf-8") if given else await _original(file)
    intake = request.app.state.intake
    async with intake.lock:
        existing = await request.app.state.lookup_doc(meta["doc_id"])
        if mode == "new" and not existing and await intake.pending_new(meta["doc_id"]):
            raise ApiError(409, "CONFLICT", "같은 문서 ID 의 업로드가 처리 중입니다.")
        _check_access(ctx, mode, meta, existing)
        key = _object_key(meta)
        object_version, sha = await put_raw(request.app.state, key, data, uploader=str(ctx.user_id),
                                            reason=str(form.get("reason") or ""))
        job = Job(str(uuid.uuid4()), str(ctx.user_id), meta["doc_id"], key, object_version, sha, warnings=warnings)
        await intake.record_intake(job)
    base = f"/admin/v1/ingestion/uploads/{job.job_id}"
    return {"job_id": job.job_id, "status": job.status, "status_url": base, "events_url": f"{base}/events",
            "warnings": warnings}


async def _original(file: UploadFile) -> bytes:
    """머리말을 고치지 않은 파일은 올린 바이트 그대로 저장(재설계 v0.6 결정 27: 원본을 그대로 둠)."""
    await file.seek(0)
    return await file.read()


async def _own_job(job_id: str, request: Request, ctx: Uploader) -> Job:
    """의존성이라 SSE 가 시작되기 전에 404 를 냄."""
    job = await request.app.state.intake.get(job_id)
    if not job or (ctx.role != "ADMIN" and job.uploader != str(ctx.user_id)):  # 남의 작업은 없는 것과 같음
        raise ApiError(404, "NOT_FOUND", "없는 작업입니다.")
    return job


OwnJob = Annotated[Job, Depends(_own_job)]


@router.get("/{job_id}")
async def job_status(job: OwnJob) -> dict[str, Any]:
    return job.view()


@router.get("/{job_id}/events", response_class=EventSourceResponse)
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
        await asyncio.sleep(POLL_S)
        job = await request.app.state.intake.get(job.job_id) or job


LookupDoc = Callable[[str], Awaitable[DocInfo | None]]


def pg_lookup(pool) -> LookupDoc:
    """이미 있는 문서의 소관 부서·허용 부서(PostgreSQL). 이름 바꾸기 PR(R)에서 테이블 이름을 `document` 로."""
    async def lookup(doc_id: str) -> DocInfo | None:
        row = await pool.fetchrow("SELECT dept_owner, allowed_depts FROM documents WHERE doc_id = $1", doc_id)
        return DocInfo(row["dept_owner"], tuple(row["allowed_depts"])) if row else None
    return lookup
