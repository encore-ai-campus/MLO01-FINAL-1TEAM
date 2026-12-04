"""통합 적재 API(약속서 03E v0.2, 재설계 v0.6 2.1, 14·15·16차 회신, pipeline.md §3): 권한 → 입력 검사 → 작업 예약 → 원본 저장 →
접수 확정 → `202`, 진행 상태.

v2.2 세 표(16차 3절): 작업 `pipeline_job` 을 `reserved` 로 먼저 넣고, S3 에 저장한 뒤 한 트랜잭션에 접수 기록 `document_intake` +
작업 `pending` + 감사 `doc_upload`(DB 계정 `rag_pipeline`). 확정된 S3 실패는 포기하며 저장 여부가 불명확하면 대조용 예약을 남깁니다.

반영(정제·마스킹·청크 분할·임베딩·게시)은 문서 처리 작업이 뒤에서 합니다. 여기서는 받기만 합니다.
"""
import asyncio
import base64
import contextlib
import hashlib
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

import asyncpg
from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from rag_pipeline.reservation_locks import JOB_LOCK, advisory_lock, connection_lost
from rag_shared import audit
from rag_shared.auth_context import AuthContext, require_active
from rag_shared.cleanse import reason_pii as pii
from rag_shared.current_version import KST, quarter
from rag_shared.errors import ApiError, ErrorDetail, error_responses
from rag_shared.limit_settings import request_limit
from rag_shared.processing import read_source
from rag_shared.rate_limits import check_upload_context, enforce
from rag_shared.source_check import validate_source
from rag_shared.version_header import FRONTMATTER, INT_TEXT, parse_source

# 본문 크기 상한은 프로세스 시작 때 공용 YAML에서 읽습니다.
MAX_UPLOAD_BYTES = request_limit("upload_max_bytes")
UPLOADERS = ("ADMIN", "DEPT_MANAGER")  # 11차 회신 3번
# 머리말이 없을 때 머리말 대신 받는 화면 입력(경계 계약 5.4). 이 순서로 머리말을 씀
FORM_KEYS = ("doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name", "dept_owner",
             "allowed_depts", "security_level", "effective_from", "effective_to")
# 머리말 없는 새 문서의 문서 ID 접두사 ← 문서 종류(명세 v0.5 2절, 18차 1절 2). `{접두사}-{소관 부서}-{순번}`
ID_PREFIX = {"official_policy": "IT", "ojt_guide": "IT", "standard_template": "STD", "benchmark_reference": "BM"}
FORM_DOC_ID = re.compile(r"(IT|STD|BM)-[A-Z0-9_]+-[0-9]{3,}")  # 화면이 머리말 없는 새 문서에 직접 넣은 ID 의 형식
SOURCE_TYPE = {"benchmark_reference": "benchmark"}  # 접수 기록 source_type ← 문서 종류. 나머지는 같은 이름(15차 2절 5번)
# 머리말 글 값 · 업로드 사유의 개인정보(15차 1절 2번, 16차 2절 #7): 치명적인 것은 입구에서 400, 연락처·급여 모양은 경고만.
# 머리말은 내용 해시에 들어가 가리지 않고, 사유는 가린 값만 감사(doc_upload)에 남김
HEADER_TEXT_KEYS = ("title", "chapter_name", "source_org", "glossary_terms")
FINAL = frozenset({"published", "pending_review", "rejected", "skipped", "failed"})
REASON_MAX = 200  # 업로드 사유는 이벤트 로그에만, 이 길이까지(pipeline.md §9)
# 접수 기록의 일시 오류: 같은 요청 안에서 다시 씀(pipeline.md §3.2). 그 밖의 오류는 바로 올림
TRANSIENT = (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, asyncpg.SerializationError,
             asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError, OSError)
RETRY_DELAYS_S = (0.2, 0.6, 1.2)  # 합쳐 2초 안 [제안]
POLL_S = 1.0  # 진행 상태 이벤트가 작업을 다시 보는 간격(화면 폴링과 같은 1초, 12차 회신 안건 3)
S3_IO_TIMEOUT_S = 30

router = APIRouter(prefix="/admin/v1/ingestion/uploads")


def trace_id(request: Request) -> str:
    """요청마다 하나. 관리 기능과 같은 `adm-` 접두사(약속서 00 의 접두사 규칙, `/admin/v1`). 오류 본문과 `doc_upload` 가 같은 값을 씀."""
    if not hasattr(request.state, "trace_id"):
        request.state.trace_id = f"adm-{uuid.uuid4().hex}"
    return request.state.trace_id


@dataclass(frozen=True)
class DocInfo:
    """이미 있는 문서의 권한 판정에 쓰는 값."""
    dept_owner: str
    allowed_depts: tuple[str, ...]
    security_level: str


@dataclass(frozen=True)
class Reservation:
    intake_id: str
    source_type: str
    warnings: list[str]


@dataclass
class Job:
    job_id: str
    uploader: str | None  # 접수 기록이 없는 작업 결과(abandoned)는 모름 → 관리자만 봄
    doc_id: str
    object_uri: str | None  # 접수 기록의 object_uri: `s3://<원천 버킷>/{doc_id}.md`(v2.2 DDL 176행 단일 키 규약)
    object_version: str | None  # 원천 버킷의 객체 버전(versionId). 버전 관리를 끈 저장소면 None
    sha256: str | None
    intake_id: str | None = None
    status: str = "accepted"
    doc_version: str | None = None
    version_id: str | None = None
    queue_position: int | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    accepted_at: str = field(default_factory=lambda: datetime.now(KST).isoformat())  # 밖으로 내는 시각은 한국 시간 +09:00(api/common.md 5절)
    finished_at: str | None = None
    trace_id: str | None = None

    def view(self) -> dict[str, Any]:
        """약속서 03E 4.1 의 필드. 원천 위치·체크섬·올린 사람·접수 기록 ID 는 내보내지 않음."""
        out = asdict(self)
        for k in ("uploader", "object_uri", "object_version", "sha256", "intake_id"):
            del out[k]
        return out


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
    errors: list[str]
    warnings: list[str] = Field(description="접수 원장에 저장된 경고 코드. 저장된 경고가 없으면 빈 배열입니다.")
    accepted_at: str
    finished_at: str | None
    trace_id: str | None


class IssuesDetail(ErrorDetail):
    """입력 · 머리말 검사 오류의 `error`: 공통 필드 + 경계 계약 5.4 오류 코드 목록(약속서 03E 5절)."""
    issues: list[str] = []


class IssuesError(BaseModel):
    error: IssuesDetail


def _conflict() -> ApiError:
    return ApiError(409, "CONFLICT", "같은 문서 ID 의 업로드가 처리 중입니다.")


class MemoryIntake:
    """시험용 접수 기록(메모리). 운영은 `PgIntake`. `doc_ids` 는 자동 채번이 피할 이미 있는 문서 ID."""

    def __init__(self, doc_ids=()) -> None:
        self.jobs: dict[str, Job] = {}  # 접수 확정된 작업
        self.reserved: dict[str, str] = {}  # job_id → 문서 ID
        self.abandoned: dict[str, tuple[str, str]] = {}  # job_id → (문서 ID, 결과 코드)
        self.doc_ids = set(doc_ids)
        self.denied: list[dict[str, Any]] = []  # acl_denied 감사 detail

    @contextlib.asynccontextmanager
    async def upload_session(self, job_id: str):
        yield self

    async def prepare_put(self, job_id: str, sha256: str) -> None:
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
            raise _conflict()
        self.reserved[job_id] = doc_id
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


# 자동 채번: 같은 접두사의 가장 큰 순번 + 1. 아직 게시 전(작업 · 접수 기록 · 작업 결과에만 있는 ID)도 셈 — 처리 중인 새 문서와 번호가 겹치지 않게
NEXT_NUMBER_SQL = """
SELECT coalesce(max(substr(k, length($1) + 1)::numeric), 0) + 1 FROM (
    SELECT doc_id AS k FROM document UNION ALL SELECT doc_lineage_key FROM document_intake
    UNION ALL SELECT doc_lineage_key FROM pipeline_job UNION ALL SELECT doc_lineage_key FROM pipeline_job_result) s
WHERE left(k, length($1)) = $1 AND substr(k, length($1) + 1) ~ '^[0-9]+$'"""

ACTIVE_JOB_SQL = """
SELECT j.job_id, j.job_status, j.doc_lineage_key, j.trace_id, j.created_at, i.uploaded_by, i.object_uri, i.object_version_id,
       i.file_hash, i.intake_id, i.warnings,
       CASE WHEN j.job_status = 'pending' THEN
           (SELECT count(*) FROM pipeline_job p WHERE p.job_status = 'pending' AND p.created_at < j.created_at)
       END AS ahead
FROM pipeline_job j LEFT JOIN document_intake i ON i.intake_id = j.intake_id
WHERE j.job_id = $1"""

RESULT_SQL = """
SELECT r.job_id, r.outcome, r.result_code, r.error_message, r.doc_lineage_key, r.trace_id, r.finished_at, r.version_id,
       i.uploaded_by, i.object_uri, i.object_version_id, i.file_hash, i.intake_id, i.created_at, i.warnings,
       v.doc_version, v.version_status
FROM pipeline_job_result r LEFT JOIN document_intake i ON i.intake_id = r.intake_id
LEFT JOIN document_version v ON v.version_id = r.version_id
WHERE r.job_id = $1"""


RESERVED_SQL = """
SELECT job_id, doc_lineage_key, trace_id, reservation_intake_id, reservation_uploaded_by,
       reservation_source_type, reservation_warnings, reservation_sha256, reservation_put_started_at
FROM pipeline_job WHERE job_id = $1 AND job_type = 'ingest' AND job_status = 'reserved'
"""
CONFIRMED_SQL = """
SELECT EXISTS (
    SELECT 1 FROM document_intake i
    JOIN (SELECT intake_id, trace_id FROM pipeline_job WHERE job_id = $1 AND job_status IN ('pending', 'processing')
          UNION ALL SELECT intake_id, trace_id FROM pipeline_job_result WHERE job_id = $1) j USING (intake_id)
    WHERE i.intake_id = $2 AND i.object_uri = $3 AND i.object_version_id = $4
      AND i.file_hash = $5 AND i.trace_id IS NOT DISTINCT FROM $6 AND j.trace_id IS NOT DISTINCT FROM $6
)
"""


def _kst(ts: datetime | None) -> str | None:
    # asyncpg 는 TIMESTAMPTZ 를 연결 시간대와 관계없이 UTC 로 돌려줌 → 밖으로 낼 때 한국 시간 +09:00(api/common.md 5절)
    return ts.astimezone(KST).isoformat() if ts else None


def _str(v: Any) -> str | None:
    return str(v) if v is not None else None


class PgIntake:
    """작업 예약 · 접수 확정 · 포기 · 진행 상태(pipeline.md §3.1 9~11 · §3.2 · §3.3). 계보 키는 단건 업로드라 `doc_id`(15차 2절 4번).
    같은 문서의 새 문서 동시 접수는 예약 트랜잭션의 계보 키 잠금(`pg_advisory_xact_lock(5, …)`, §3.2)으로 막아 업로드 서버가 여럿이어도 됨."""

    def __init__(self, pool, conn=None) -> None:
        self.pool, self.conn = pool, conn

    def _connection(self):
        return contextlib.nullcontext(self.conn) if self.conn is not None else self.pool.acquire()

    @contextlib.asynccontextmanager
    async def upload_session(self, job_id: str):
        async with self.pool.acquire() as conn, advisory_lock(conn, JOB_LOCK, job_id, wait=True):
            yield PgIntake(self.pool, conn)

    async def reserve(self, job_id: str, doc_id: str, *, uploader: str, new_doc: bool, trace_id: str,
                      assign: str | None = None, reservation: Reservation | None = None) -> str:
        """채번과 예약은 한 트랜잭션에 넣고 PUT 전에 커밋."""
        async with self._connection() as conn, conn.transaction():
            if assign:
                await conn.execute("SELECT pg_advisory_xact_lock(6, hashtext($1))", assign)
                doc_id = f"{assign}{int(await conn.fetchval(NEXT_NUMBER_SQL, assign)):03d}"
            await conn.execute("SELECT pg_advisory_xact_lock(5, hashtext($1))", doc_id)
            if new_doc and await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pipeline_job WHERE doc_lineage_key = $1)", doc_id):
                raise _conflict()
            ids = (uuid.UUID(reservation.intake_id), uuid.UUID(uploader), reservation.source_type,
                   reservation.warnings) if reservation else (None, None, None, None)
            await conn.execute("""
                INSERT INTO pipeline_job (job_id, job_type, job_status, doc_lineage_key, trace_id,
                    reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings)
                VALUES ($1, 'ingest', 'reserved', $2, $3, $4, $5, $6, $7)
            """, uuid.UUID(job_id), doc_id, trace_id, *ids)
        return doc_id

    async def prepare_put(self, job_id: str, sha256: str) -> None:
        async with self._connection() as conn:
            updated = await conn.execute("""
                UPDATE pipeline_job SET reservation_sha256 = $2, reservation_put_started_at = clock_timestamp()
                WHERE job_id = $1 AND job_type = 'ingest' AND job_status = 'reserved'
                  AND reservation_intake_id IS NOT NULL AND reservation_put_started_at IS NULL
            """, uuid.UUID(job_id), sha256)
            if updated != "UPDATE 1":
                raise RuntimeError("PUT을 시작할 예약을 확인하지 못했습니다")

    async def abandon(self, job_id: str, doc_id: str, code: str, trace_id: str, *, expected=None) -> None:
        """소유 중인 예약을 기존 포기 트랜잭션으로 종결."""
        async with self._connection() as conn, conn.transaction():
            row = await conn.fetchrow(RESERVED_SQL + " FOR UPDATE", uuid.UUID(job_id))
            if row is None or row["doc_lineage_key"] != doc_id or (expected is not None and row != expected):
                raise RuntimeError("포기할 작업 예약을 확인하지 못했습니다")
            await conn.execute(
                "INSERT INTO pipeline_job_result (job_id, job_type, doc_lineage_key, outcome, result_code, error_message, trace_id)"
                " VALUES ($1, 'ingest', $2, 'abandoned', $3, $4, $5)", uuid.UUID(job_id), doc_id, code, code, trace_id)
            await conn.execute("DELETE FROM pipeline_job WHERE job_id = $1", uuid.UUID(job_id))

    async def confirmed(self, job: Job) -> bool:
        async with self._connection() as conn:
            return await self._confirmed(conn, job)

    @staticmethod
    async def _confirmed(conn, job: Job) -> bool:
        return await conn.fetchval(CONFIRMED_SQL, uuid.UUID(job.job_id), uuid.UUID(job.intake_id), job.object_uri,
                                   job.object_version, job.sha256, job.trace_id)

    async def record_intake(self, job: Job, *, source_type: str, detail: dict[str, Any], ip: str | None) -> None:
        """같은 세션에서 확정 재시도. 성립한 접수는 정확한 작업·판으로만 확인."""
        for delay in (*RETRY_DELAYS_S, None):
            try:
                return await self._record(job, source_type, detail, ip)
            except asyncpg.UniqueViolationError:
                if await self.confirmed(job):
                    return
                raise
            except TRANSIENT:
                if delay is None or (self.conn is not None and connection_lost(self.conn)):
                    raise ApiError(503, "SERVICE_UNAVAILABLE", "접수를 기록하지 못했습니다. 잠시 뒤 다시 올려 주세요.") from None
                await asyncio.sleep(delay)

    async def _record(self, job: Job, source_type: str, detail: dict[str, Any], ip: str | None,
                      *, via: str = "upload", expected=None) -> None:
        async with self._connection() as conn, conn.transaction():
            jid, iid, actor = uuid.UUID(job.job_id), uuid.UUID(job.intake_id), uuid.UUID(job.uploader)
            row = await conn.fetchrow(RESERVED_SQL + " FOR UPDATE", jid)
            if row is None:
                if await self._confirmed(conn, job):
                    return
                raise RuntimeError("예약한 작업 행이 없습니다")
            if (expected is not None and row != expected) or not row["reservation_put_started_at"]:
                raise RuntimeError("확정할 작업 예약이 변경됐습니다")
            identity = {
                "doc_lineage_key": job.doc_id, "trace_id": job.trace_id, "reservation_intake_id": iid,
                "reservation_uploaded_by": actor, "reservation_source_type": source_type,
                "reservation_warnings": job.warnings, "reservation_sha256": job.sha256,
            }
            if any(row[key] != value for key, value in identity.items()):
                raise RuntimeError("확정할 작업 예약이 일치하지 않습니다")
            await conn.execute("""
                INSERT INTO document_intake (intake_id, kind, via, doc_lineage_key, sync_quarter, source_type, object_uri,
                    object_version_id, file_hash, uploaded_by, trace_id, warnings)
                VALUES ($1, 'ingest', $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            """, iid, via, job.doc_id, quarter(datetime.now(KST)), source_type, job.object_uri, job.object_version,
                job.sha256, actor, job.trace_id, job.warnings)
            await conn.execute("""
                UPDATE pipeline_job SET job_status = 'pending', intake_id = $2,
                    reservation_intake_id = NULL, reservation_uploaded_by = NULL, reservation_source_type = NULL,
                    reservation_warnings = NULL, reservation_sha256 = NULL, reservation_put_started_at = NULL
                WHERE job_id = $1
            """, jid, iid)
            await audit.record(conn, "doc_upload", actor, None, detail, ip)

    async def acl_denied(self, actor, detail: dict[str, Any], ip: str | None, trace_id: str) -> None:
        """올리기 권한 거부 감사(상태를 바꾸지 않는 기록이라 쓰지 못해도 진행, audit.try_record)."""
        await audit.try_record(self.pool, trace_id, "acl_denied", actor, None, detail, ip)

    async def get(self, job_id: str) -> Job | None:
        """작업(진행 중) → 작업 결과(끝남) → 판 순서로 읽음(§3.3). `reserved` 는 아직 `job_id` 를 돌려주기 전이라 없는 것으로 봄."""
        try:
            jid = uuid.UUID(job_id)
        except ValueError:
            return None
        if row := await self.pool.fetchrow(ACTIVE_JOB_SQL, jid):
            if row["job_status"] == "reserved":
                return None
            return Job(job_id, _str(row["uploaded_by"]), row["doc_lineage_key"], row["object_uri"], row["object_version_id"],
                       row["file_hash"], _str(row["intake_id"]), status="accepted" if row["job_status"] == "pending" else "processing",
                       queue_position=row["ahead"], warnings=row["warnings"] or [], accepted_at=_kst(row["created_at"]), trace_id=row["trace_id"])
        row = await self.pool.fetchrow(RESULT_SQL, jid)
        if not row:
            return None  # 없거나 90일 보관이 지남
        outcome, vs = row["outcome"], row["version_status"]
        if outcome == "done":  # 판의 지금 상태. 게시 뒤 대체되어 archived 여도 published
            status = "pending_review" if vs == "pending_review" else "rejected" if vs in (None, "rejected") else "published"
        else:
            status = "skipped" if outcome == "skipped" else "failed"  # abandoned 도 failed(+ 결과 코드)
        errors = (row["error_message"] or row["result_code"] or "").split() if status == "failed" else []
        return Job(job_id, _str(row["uploaded_by"]), row["doc_lineage_key"], row["object_uri"], row["object_version_id"],
                   row["file_hash"], _str(row["intake_id"]), status=status, doc_version=row["doc_version"],
                   version_id=_str(row["version_id"]), errors=errors, warnings=row["warnings"] or [],
                   accepted_at=_kst(row["created_at"] or row["finished_at"]),
                   finished_at=_kst(row["finished_at"]), trace_id=row["trace_id"])


def _invalid(issues: list[str], message: str = "입력·머리말 검사에 걸렸습니다.") -> ApiError:
    return ApiError(422, "VALIDATION_FAILED", message, {"issues": issues})


def _line(key: str, value: Any) -> str:
    """`parse_source` 가 읽는 한 줄. 목록은 `[a, b]`, 정수는 그대로, 그 밖은 큰따옴표."""
    if isinstance(value, list):
        return f"{key}: [{', '.join(value)}]"
    return f"{key}: {value}" if isinstance(value, int) else f'{key}: "{value}"'


def _form_meta(form, doc_id: str | None = None) -> dict[str, Any]:
    """화면 입력 → 머리말 값. 빈 값은 뺌. 허용 부서는 여러 번 보내거나 쉼표로 이음. `doc_id` 는 서버가 매긴 문서 ID."""
    meta: dict[str, Any] = {"doc_id": doc_id} if doc_id else {}
    for key in FORM_KEYS:
        if key in meta:
            continue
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


def _with_header(text: str, form, doc_id: str | None = None) -> tuple[str, dict[str, Any]]:
    """(저장할 글, 머리말에 써 넣은 값). 머리말이 있으면 화면 입력은 `effective_to`(와 새 버전의 대상 `doc_id`)만, 없으면 화면 입력으로 머리말을 씀.
    쓴 머리말을 다시 읽어 값이 같지 않으면(큰따옴표·쉼표·줄바꿈이 든 값) 받지 않음. `doc_id` 는 머리말 없는 새 문서에 서버가 매긴 ID."""
    given = _form_meta(form, doc_id)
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


def header_pii(meta: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(막을 것, 경고) — `DATA:PII_IN_HEADER:{키}:{종류}`·`WARN:PII_IN_HEADER:{키}:{종류}`."""
    block, warn = [], []
    for key in HEADER_TEXT_KEYS:
        value = meta.get(key)
        text = " ".join(value) if isinstance(value, list) else value
        if not text:
            continue
        _, b, w = pii(str(text))
        block += [f"DATA:PII_IN_HEADER:{key}:{k}" for k in b]
        warn += [f"WARN:PII_IN_HEADER:{key}:{k}" for k in w]
    return block, warn


async def put_raw(state, key: str, data: bytes, *, uploaded_by: str, intake_id: str, sha256: str) -> str:
    """원천 버킷에 사전 확정한 SHA-256과 원본을 보내 객체 버전을 받습니다. 키는 `{doc_id}.md` 하나(16차 3절 #10).
    메타데이터는 대조가 빠진 접수를 되살릴 때 쓰는 `intake_id`·`uploaded_by` 만(16차 2절 #7, 사유는 감사에만, pipeline.md §9)."""
    kw: dict[str, Any] = {"Bucket": state.cfg.raw_bucket, "Key": key, "Body": data, "ContentType": "text/markdown; charset=utf-8",
                          "ChecksumSHA256": base64.b64encode(bytes.fromhex(sha256)).decode(),
                          "Metadata": {"intake_id": intake_id, "uploaded_by": uploaded_by}}
    if state.cfg.kms_key_id:  # 운영 S3: 버킷 정책이 이 키의 SSE-KMS 가 아닌 업로드를 거부(재설계 v0.6 2.1 표). RustFS 시험은 없음
        kw |= {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": state.cfg.kms_key_id}
    async with asyncio.timeout(S3_IO_TIMEOUT_S):
        res = await asyncio.to_thread(state.s3.put_object, **kw)
    if not res.get("VersionId") or res["VersionId"] == "null":  # 판을 지정해 읽고 같은 판 중복 접수를 막는 데 필요(경계 계약 v2.1 1.1). 운영 오류 → 500
        raise RuntimeError("원천 버킷이 판 ID 를 돌려주지 않았습니다(버전 관리 확인)")
    return res["VersionId"]


def definitive_put_failure(exc: Exception) -> bool:
    if not isinstance(exc, ClientError):
        return False
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    code = exc.response.get("Error", {}).get("Code", "")
    return 400 <= status < 500 and status not in (408, 429) and code not in ("RequestTimeout", "RequestTimeoutException")


class _UploadDenied(ApiError):
    """문서 접근 거부의 감사 사유는 HTTP 오류 본문에 노출하지 않습니다."""

    def __init__(self, status: int, code: str, message: str,
                 reason: Literal["dept_forbidden", "grade_a_denied", "not_found"]):
        super().__init__(status, code, message)
        self.reason = reason


def _check_access(ctx: AuthContext, mode: str, meta: dict[str, Any], existing: DocInfo | None) -> None:
    """409·404·403·422. 부서 관리자는 소관 부서가 자기 부서인 문서만(새 버전은 기존 문서와 새 머리말 둘 다).
    볼 수 없는 문서의 새 버전은 404(존재를 알리지 않음, 약속서 00 4.2). 관리자도 열람 부서(소속 · 겸직)에 들지 않은 A급 문서는 404
    (16차 4절 #2). 문서 ID 는 겹칠 수 없어 새 문서의 409 는 볼 수 없어도 냄. 새 판의 소관 부서 · 열람 값은 문서 값과 같아야 함."""
    if mode == "new" and existing:
        raise ApiError(409, "CONFLICT", "이미 있는 문서 ID 입니다.")
    if mode == "new_version":
        if ctx.role != "ADMIN":
            sees = {ctx.dept_code, *ctx.extra_depts, "ALL_EMP", "PUBLIC"}
            if not existing or not sees & set(existing.allowed_depts):
                reason = "grade_a_denied" if existing and existing.security_level == "A" else "not_found"
                raise _UploadDenied(404, "NOT_FOUND", "없는 문서입니다.", reason)
            if existing.dept_owner != ctx.dept_code:
                raise _UploadDenied(403, "ROLE_REQUIRED", "자기 부서 문서만 올릴 수 있습니다.", "dept_forbidden")
        elif not existing or (existing.security_level == "A" and not {ctx.dept_code, *ctx.extra_depts} & set(existing.allowed_depts)):
            reason = "grade_a_denied" if existing else "not_found"
            raise _UploadDenied(404, "NOT_FOUND", "없는 문서입니다.", reason)
        changed = []  # 관리자도. 소관 부서(15차 2절 3번) · 열람 값(16차 4절 #8)은 관리 화면에서 먼저 바꿈
        if meta["dept_owner"] != existing.dept_owner:
            changed.append("DATA:DEPT_OWNER_CHANGED")
        level = meta.get("security_level")  # 적지 않은 등급은 문서 값을 이어받음(워커가 문서 값으로 씀)
        if set(meta["allowed_depts"]) != set(existing.allowed_depts) or (level not in (None, "") and str(level) != existing.security_level):
            changed.append("DATA:ACL_CHANGED")
        if changed:  # 소관 부서만이면 전과 같은 문구
            what = "·".join({"DATA:DEPT_OWNER_CHANGED": "소관 부서", "DATA:ACL_CHANGED": "열람 값"}[c] for c in changed)
            raise _invalid(changed, f"{what}{'를' if what.endswith('부서') else '을'} 바꾸려면 관리 화면에서 먼저 바꾼 뒤 올립니다.")
    if ctx.role != "ADMIN" and meta["dept_owner"] != ctx.dept_code:
        raise _UploadDenied(403, "ROLE_REQUIRED", "자기 부서 문서만 올릴 수 있습니다.", "dept_forbidden")


async def _uploader(ctx: Annotated[AuthContext, Depends(require_active)]) -> AuthContext:
    if ctx.role not in UPLOADERS:
        raise ApiError(403, "ROLE_REQUIRED", "관리자·부서 관리자만 문서를 올릴 수 있습니다.")
    return ctx


Uploader = Annotated[AuthContext, Depends(_uploader)]


async def _deny(request: Request, ctx: AuthContext, detail: dict[str, Any]) -> None:
    """올리기 권한 거부를 감사에 남깁니다(16차 2절 #1)."""
    tid = trace_id(request)
    await request.app.state.intake.acl_denied(ctx.user_id, {**detail, "trace_id": tid}, audit.client_ip(request), tid)


async def _upload_role(request: Request, ctx: Annotated[AuthContext, Depends(require_active)]) -> AuthContext:
    await check_upload_context(request, ctx)
    try:
        return await _uploader(ctx)
    except ApiError as e:
        await _deny(request, ctx, {"doc_id": None, "mode": None, "code": e.code})
        raise


_TEXT = {"type": "string"}
# 올리기 요청 본문(약속서 03E 2절). 본문을 직접 읽어(request.form) FastAPI 가 모르므로 Swagger 에 손으로 적음
UPLOAD_BODY = {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
    "type": "object", "required": ["file", "mode"], "properties": {
        "file": {"type": "string", "format": "binary", "description": "원본 파일(.md, UTF-8)"},
        "mode": {"type": "string", "enum": ["new", "new_version"]},
        "doc_id": {"type": "string", "description": "mode=new_version 이면 필수(고른 문서). 머리말 없는 새 문서에서 비우면 서버가 매김"},
        "reason": {"type": "string", "description": "올리는 까닭. 앞 200자만 업로드 기록에. 주민·외국인등록·여권·운전면허·카드·계좌번호 "
                                                   "모양이면 400, 연락처·급여 모양은 가리고 경고"},
        "effective_to": {"type": "string", "format": "date", "description": "효력 종료일. 머리말이 있는 파일에도 넣을 수 있음"},
        # 아래는 파일에 머리말이 없을 때만(있는데 보내면 422). 뜻 · 허용 값은 경계 계약 5.4
        "title": _TEXT, "doc_type": {"type": "string", "enum": list(ID_PREFIX)}, "knowledge_pack": _TEXT, "dept_owner": _TEXT,
        "allowed_depts": {"type": "array", "items": _TEXT, "description": "같은 이름으로 여러 번 또는 쉼표로 이음(FIN,HR)"},
        "source_tier": {"type": "integer", "enum": [1, 2]}, "security_level": {"type": "string", "enum": ["A", "B", "C", "D"]},
        "effective_from": {"type": "string", "format": "date"}, "chapter_id": _TEXT, "chapter_name": _TEXT}}}}}}


@router.post("", status_code=202, max_body_size=MAX_UPLOAD_BYTES, summary="문서 올리기", openapi_extra=UPLOAD_BODY, responses=error_responses({
    400: ("VALIDATION_FAILED: 머리말 글 값 · 업로드 사유에 주민·외국인등록·여권·운전면허·카드·계좌번호 모양이 있음", IssuesError),
    401: None,
    403: "ROLE_REQUIRED: 관리자·부서 관리자가 아님, 부서 관리자가 자기 부서가 아닌 문서를 올림 · "
         "ACCOUNT_PENDING · ACCOUNT_REJECTED · ACCOUNT_INACTIVE",
    404: "NOT_FOUND: mode=new_version 인데 그 문서가 없거나 볼 수 없음, 열람 부서에 들지 않은 A급 문서의 새 판",
    409: "CONFLICT: mode=new 인데 그 문서 ID가 이미 등록됐거나, 같은 문서 ID의 업로드가 처리 중임",
    413: "파일이 크기 상한을 넘음. 받는 도중에 끊으므로 본문 모양이 다를 수 있음",
    422: ("VALIDATION_FAILED: 입력·머리말 검사에 걸림(error.issues 에 오류 코드 목록)", IssuesError),
    429: None,
    500: None,
    503: "SERVICE_UNAVAILABLE: 원본 S3 저장에 실패했거나, 일시 오류 재시도 후에도 PostgreSQL 접수 확정을 확인하지 못했습니다. "
         "마지막 커밋 응답이 유실된 경우 실제 접수가 기록되어 있을 수 있습니다. "
         "호출 한도를 확인하지 못한 경우에도 반환합니다.",
}))
async def upload(request: Request, ctx: Annotated[AuthContext, Depends(_upload_role)]) -> Accepted:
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
        raw = (await file.read()).decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        raise _invalid(["DATA:INVALID_VALUE:file"], "UTF-8 이 아닌 파일입니다.") from None
    assign = None  # 머리말 없는 새 문서에 문서 ID 가 없으면 서버가 매김(명세 v0.5 2절). 검사는 순번 000 으로 하고 예약 때 번호를 정함
    if mode == "new" and not raw.startswith("---"):
        if target and not FORM_DOC_ID.fullmatch(target):
            raise _invalid(["DATA:INVALID_VALUE:doc_id"], "문서 ID 형식이 아닙니다(예: IT-FIN-031).")
        if not target:
            assign = f"{ID_PREFIX.get(str(form.get('doc_type') or ''), 'IT')}-{str(form.get('dept_owner') or '').strip()}-"
    text, given = _with_header(raw, form, assign and assign + "000")
    source = read_source(text)
    if source.parse_error:
        raise _invalid([source.parse_error])
    errors, warnings = validate_source(source.meta, departments=request.app.state.departments)
    if errors:
        raise _invalid(errors)
    meta = source.meta
    pii_block, pii_warn = header_pii(meta)
    reason, reason_block, reason_warn = pii(str(form.get("reason") or ""))  # 감사에 넣기 전에 거름(16차 2절 #7)
    if pii_block or reason_block:
        where = "머리말 글 값" if pii_block else "업로드 사유"
        raise ApiError(400, "VALIDATION_FAILED", f"{where}에 주민·외국인등록·여권·운전면허·카드·계좌번호가 있습니다.",
                       {"issues": [*pii_block, *(f"DATA:PII_IN_REASON:{k}" for k in reason_block)]})
    # 접수 원장에는 업로드 파일에서 읽은 키 이름을 남기지 않습니다.
    warnings = ["WARN:UNKNOWN_KEY:redacted" if code.startswith("WARN:UNKNOWN_KEY:") else code for code in warnings]
    warnings = [*warnings, *pii_warn, *(f"WARN:PII_IN_REASON:{k}" for k in reason_warn)]
    if mode == "new_version" and meta["doc_id"] != target:
        raise _invalid(["DATA:INVALID_VALUE:doc_id"], "고른 문서와 파일 머리말의 문서 ID 가 다릅니다.")
    intake, tid, uploader = request.app.state.intake, trace_id(request), str(ctx.user_id)
    existing = None if assign else await request.app.state.lookup_doc(meta["doc_id"])
    try:
        _check_access(ctx, mode, meta, existing)
    except _UploadDenied as e:
        await _deny(request, ctx, {
            "via": "upload", "doc_id": None if assign else meta["doc_id"], "mode": mode,
            "http_status": e.http_status, "reason": e.reason, "actor_role": ctx.role.lower(),
        })
        raise
    await enforce(request, ctx, "upload", tid)
    job_id, intake_id = str(uuid.uuid4()), str(uuid.uuid4())
    source_type = SOURCE_TYPE.get(meta["doc_type"], meta["doc_type"])
    reservation = Reservation(intake_id, source_type, warnings)
    job = None
    try:
        async with intake.upload_session(job_id) as session:
            doc_id = await session.reserve(job_id, meta["doc_id"], uploader=uploader, new_doc=mode == "new", trace_id=tid,
                                           assign=assign, reservation=reservation)
            if assign:
                text, given = _with_header(raw, form, doc_id)
            data = text.encode("utf-8") if given else await _original(file)
            key = f"{doc_id}.md"
            sha = hashlib.sha256(data).hexdigest()
            await session.prepare_put(job_id, sha)
            try:
                object_version = await put_raw(request.app.state, key, data, uploaded_by=uploader, intake_id=intake_id,
                                               sha256=sha)
            except Exception as exc:
                if definitive_put_failure(exc):
                    await session.abandon(job_id, doc_id, "OPS:RAW_PUT_FAILED", tid)
                if isinstance(exc, RuntimeError):
                    raise
                raise ApiError(503, "SERVICE_UNAVAILABLE", "원본을 저장하지 못했습니다. 잠시 뒤 다시 올려 주세요.") from None
            job = Job(job_id, uploader, doc_id, f"s3://{request.app.state.cfg.raw_bucket}/{key}", object_version, sha, intake_id,
                      warnings=warnings, trace_id=tid)
            detail = {"intake_id": intake_id, "doc_id": doc_id, "mode": mode, "object_key": key, "object_version": object_version,
                      "sha256": sha, "reason": reason[:REASON_MAX], "warnings": len(warnings), "trace_id": tid}
            await session.record_intake(job, source_type=source_type, detail=detail, ip=audit.client_ip(request))
    except (ApiError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError, RuntimeError):
        # A dead upload session cannot write. Once it is returned, only verify the exact receipt.
        confirmed = False
        if job is not None:
            with contextlib.suppress(*TRANSIENT):
                confirmed = await intake.confirmed(job)
        if not confirmed:
            raise
    base = f"/admin/v1/ingestion/uploads/{job.job_id}"
    return {"job_id": job.job_id, "status": job.status, "doc_id": doc_id, "status_url": base, "events_url": f"{base}/events",
            "warnings": warnings, "trace_id": tid}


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


JOB_ERRORS = error_responses({  # 경로 인자(job_id 문자열)뿐이라 422 는 나올 수 없음(FastAPI 가 넣는 기본 422 는 main.create_app 에서 뺌)
    401: None,
    403: "ROLE_REQUIRED · ACCOUNT_PENDING · ACCOUNT_REJECTED · ACCOUNT_INACTIVE",
    404: "NOT_FOUND: 없는 job_id, 남의 job_id, 90일 지난 job_id",
    500: None, 503: None})
JOB_PATHS = ("/admin/v1/ingestion/uploads/{job_id}", "/admin/v1/ingestion/uploads/{job_id}/events")


@router.get("/{job_id}", summary="진행 상태 조회(폴링)", responses=JOB_ERRORS)
async def job_status(job: OwnJob) -> JobView:
    return job.view()


# SSE 한 건의 모양(OpenAPI 3.2 itemSchema). data 는 조회(4.1)와 같은 본문의 JSON
SSE_ITEM = {"type": "object", "required": ["event", "data"], "properties": {
    "event": {"const": "status"},
    "data": {"type": "string", "contentMediaType": "application/json", "contentSchema": {"$ref": "#/components/schemas/JobView"}}}}


@router.get("/{job_id}/events", response_class=EventSourceResponse, summary="진행 상태 이벤트(SSE)", responses={
    200: {"description": "상태가 바뀔 때마다 `event: status` 와 접수 경고를 포함한 진행 상태 본문(`data:`). 끝 상태를 보낸 뒤 닫음",
          "content": {"text/event-stream": {"itemSchema": SSE_ITEM}},
          "headers": {"Cache-Control": {"description": "no-cache", "schema": _TEXT},  # 웹 앞단(nginx)이 모아 보내지 않게(4.2)
                      "X-Accel-Buffering": {"description": "no", "schema": _TEXT}}},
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
        await asyncio.sleep(POLL_S)
        job = await request.app.state.intake.get(job.job_id) or job


LookupDoc = Callable[[str], Awaitable[DocInfo | None]]


def pg_lookup(pool) -> LookupDoc:
    """이미 있는 문서의 소관 부서·허용 부서(PostgreSQL). 이름 바꾸기 PR(R)에서 테이블 이름을 `document` 로."""
    async def lookup(doc_id: str) -> DocInfo | None:
        row = await pool.fetchrow("SELECT dept_owner, allowed_depts, security_level FROM document WHERE doc_id = $1", doc_id)
        return DocInfo(row["dept_owner"], tuple(row["allowed_depts"]), row["security_level"]) if row else None
    return lookup
