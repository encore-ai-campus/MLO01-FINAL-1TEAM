"""v2.3 ingest reservation and receipt store shared by the HTTP app and worker."""
import asyncio
import contextlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

import asyncpg

from rag_pipeline.builder_upload import BUILDER
from rag_pipeline.config import DEFAULT_S3_IO_TIMEOUT_S
from rag_pipeline.reservation_locks import JOB_LOCK, advisory_lock, connection_lost
from rag_pipeline.warning_codes import normalize_warning_codes
from rag_shared import audit
from rag_shared.current_version import KST, quarter
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Viewer, stored_view
from rag_shared.upload_formats import MARKDOWN
from rag_shared.version_header import HEAD_CHARS, REPLACES_KEY, own_header
from rag_shared.workflow_policy import BATCH

# 접수 기록의 일시 오류: 같은 요청 안에서 다시 씀(pipeline.md §3.2). 그 밖의 오류는 바로 올림
TRANSIENT = (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, asyncpg.SerializationError,
             asyncpg.DeadlockDetectedError, asyncpg.LockNotAvailableError, OSError)
DEFAULT_INTAKE_RETRY_DELAYS_S = (0.2, 0.6, 1.2)
RETRY_DELAYS_S = DEFAULT_INTAKE_RETRY_DELAYS_S  # 합쳐 2초 안 [제안]
S3_IO_TIMEOUT_S = DEFAULT_S3_IO_TIMEOUT_S


def reservation_conflict() -> ApiError:
    return ApiError(409, "CONFLICT", "같은 문서 ID 의 업로드가 처리 중입니다.")


class ReservationChanged(RuntimeError):
    pass


def is_batch(intake_id: uuid.UUID) -> bool:
    """이관 명령의 접수인지. 그 접수 번호만 경로에서 나온 uuid5 라, 끊긴 접수를 대조가 확정할 때도 앎."""
    return intake_id.version == 5


@dataclass(frozen=True)
class Reservation:
    intake_id: str
    source_type: str
    warnings: list[str]
    requires_review: bool = False
    accepted_scope: dict[str, Any] | None = None  # 접수 때 확정한 열람 범위 `{security_level, allowed_depts}`. 작업 행에 남아 재시도 · 복구에도 그대로
    source_format: str = MARKDOWN
    uploader_view: Viewer | None = None  # 올린 사람이 이때 볼 수 있던 문서의 범위(한시로 열린 부서도). 부딪치는 규정 때문에 검수로 돌릴지 워커가 봄
    stated: Mapping[str, Any] = field(default_factory=dict)  # 접수할 때 정해 감사에 적을 칸(모드, 빌더의 근거 · 양식 · 수치 확인). 끊긴 접수를 대조가 확정해도 같게 적음. 사유 글은 두지 않음
    accepted_role: str | None = None  # 접수 때 올린 사람의 역할(`user_account.role` 의 값). 게시 직전에 견줌(20261227_06)
    accepted_doc_type: str | None = None  # 새 판이면 접수 때 문서의 종류. 새 문서는 None


@dataclass
class Job:
    job_id: str
    uploader: str | None  # 접수 기록이 없는 작업 결과(abandoned)는 모름 → 모두에게 남의 작업
    doc_id: str
    object_uri: str | None  # 접수 기록의 object_uri: `store://original/{doc_id}.md`(앞서 적은 것은 `s3://<원천 버킷>/…`)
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
    requires_review: bool = False
    source_format: str | None = MARKDOWN  # 접수 기록이 없는 작업 결과(abandoned)는 모름
    reject_reason: str | None = None
    replaces_doc_id: str | None = None  # 빌더가 발행한 판이 대신하려던 표준 양식
    version_head: str | None = None  # 판 머리말(반려 사유 열람 판정용, view 응답에는 내지 않음)

    def __post_init__(self) -> None:
        self.warnings = normalize_warning_codes(self.warnings)

    def view(self, viewer: str | None = None) -> dict[str, Any]:
        """약속서 03E 4.1 의 필드. 원천 위치·체크섬·올린 사람·접수 기록 ID·내부 검수 플래그는 내보내지 않음.
        반려 사유는 올린 본인에게만: 남의 작업을 보는 시스템 관리자에게 소속 밖 A급의 사유가 새지 않게."""
        out = asdict(self)
        for k in ("uploader", "object_uri", "object_version", "sha256", "intake_id", "requires_review", "replaces_doc_id", "version_head"):
            del out[k]
        if viewer is None or viewer != self.uploader:
            out["reject_reason"] = None
        return out
# 자동 채번: 같은 접두사의 가장 큰 순번 + 1. 아직 게시 전(작업 · 접수 기록 · 작업 결과에만 있는 ID)도 셈 — 처리 중인 새 문서와 번호가 겹치지 않게
NEXT_NUMBER_SQL = """
SELECT coalesce(max(substr(k, length($1) + 1)::numeric), 0) + 1 FROM (
    SELECT doc_id AS k FROM document UNION ALL SELECT doc_lineage_key FROM document_intake
    UNION ALL SELECT doc_lineage_key FROM pipeline_job UNION ALL SELECT doc_lineage_key FROM pipeline_job_result) s
WHERE left(k, length($1)) = $1 AND substr(k, length($1) + 1) ~ '^[0-9]+$'"""

# 앞에 기다리는 수: 바꿀 문서는 한 번에 하나라, 바꿀 것이 없는 작업은 앞의 문서들을 지나감. 같은 문서의 앞 작업은 기다림(워커의 `CLAIM_SQL`)
ACTIVE_JOB_SQL = """
SELECT j.job_id, j.job_status, j.doc_lineage_key, j.trace_id, j.created_at, i.uploaded_by, i.object_uri, i.object_version_id,
       i.file_hash, i.intake_id, i.source_format, {warnings} AS warnings,
       CASE WHEN j.job_status = 'pending' THEN
           (SELECT count(*) FROM pipeline_job p LEFT JOIN document_intake pi ON pi.intake_id = p.intake_id
            WHERE p.job_status = 'pending'
              AND (coalesce(pi.via = 'batch_import', FALSE), p.created_at) < (coalesce(i.via = 'batch_import', FALSE), j.created_at)
              AND (i.source_format <> $2 OR coalesce(pi.source_format, $2) = $2 OR p.doc_lineage_key = j.doc_lineage_key))
       END AS ahead
FROM pipeline_job j LEFT JOIN document_intake i ON i.intake_id = j.intake_id
WHERE j.job_id = $1 AND j.job_type = 'ingest'"""

RESULT_SQL = """
SELECT r.job_id, r.outcome, r.result_code, r.error_message, r.doc_lineage_key, r.trace_id, r.finished_at, r.version_id,
       i.uploaded_by, i.object_uri, i.object_version_id, i.file_hash, i.intake_id, i.source_format, i.created_at,
       v.doc_version, v.version_status, {warnings} AS warnings, v.convert_warnings,
       CASE WHEN v.source_origin = 'builder' THEN v.raw_markdown END AS published_rule,
       left(v.raw_markdown, {head}) AS version_head
FROM pipeline_job_result r LEFT JOIN document_intake i ON i.intake_id = r.intake_id
LEFT JOIN document_version v ON v.version_id = r.version_id WHERE r.job_id = $1 AND r.job_type = 'ingest'"""

HAS_WARNINGS_SQL = """
SELECT EXISTS (
    SELECT FROM pg_catalog.pg_attribute
    WHERE attrelid = pg_catalog.to_regclass('public.document_intake')
      AND attname = 'warnings' AND attnum > 0 AND NOT attisdropped
)"""


RESERVED_SQL = f"""
SELECT job_id, doc_lineage_key, trace_id, reservation_intake_id, reservation_uploaded_by,
       reservation_source_type, reservation_warnings, reservation_requires_review,
       coalesce(reservation_source_format, '{MARKDOWN}') AS reservation_source_format,
       reservation_sha256, reservation_bytes, reservation_put_started_at, restore_payload -> 'stated' AS stated
FROM pipeline_job WHERE job_id = $1 AND job_type = 'ingest' AND job_status = 'reserved'
"""
CONFIRMED_SQL = """
SELECT EXISTS (
    SELECT 1 FROM document_intake i
    JOIN (SELECT intake_id, trace_id FROM pipeline_job WHERE job_id = $1 AND job_status IN ('pending', 'processing')
          UNION ALL SELECT intake_id, trace_id FROM pipeline_job_result WHERE job_id = $1) j USING (intake_id)
    WHERE i.intake_id = $2 AND i.object_uri = $3 AND i.object_version_id = $4
      AND i.file_hash = $5 AND i.trace_id IS NOT DISTINCT FROM $6 AND j.trace_id IS NOT DISTINCT FROM $6
      AND i.requires_review = $7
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
        self._upload_slots = None

    def _connection(self):
        return contextlib.nullcontext(self.conn) if self.conn is not None else self.pool.acquire()

    @contextlib.asynccontextmanager
    async def upload_session(self, job_id: str):
        if self._upload_slots is None:
            # Hold back one connection for status, SSE and admission while PUTs wait on S3.
            self._upload_slots = asyncio.Semaphore(max(1, self.pool.get_max_size() - 1))
        async with self._upload_slots, self.pool.acquire() as conn, advisory_lock(conn, JOB_LOCK, job_id, wait=True):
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
                raise reservation_conflict()
            ids = (uuid.UUID(reservation.intake_id), uuid.UUID(uploader), reservation.source_type,
                   reservation.warnings, bool(reservation.requires_review), reservation.source_format) if reservation else (None,) * 6
            scope = reservation.accepted_scope if reservation else None
            accepted = (scope["security_level"], list(scope["allowed_depts"])) if scope else (None, None)
            kept = {"stated": dict(reservation.stated)} if reservation and reservation.stated else {}
            if reservation and reservation.uploader_view:
                kept["uploader_view"] = stored_view(reservation.uploader_view)
            basis = (reservation.accepted_role, reservation.accepted_doc_type) if reservation else (None, None)
            await conn.execute("""
                INSERT INTO pipeline_job (job_id, job_type, job_status, doc_lineage_key, trace_id,
                    reservation_intake_id, reservation_uploaded_by, reservation_source_type, reservation_warnings,
                    reservation_requires_review, reservation_source_format, accepted_security_level, accepted_allowed_depts,
                    restore_payload, accepted_role, accepted_doc_type)
                VALUES ($1, 'ingest', 'reserved', $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13, $14)
            """, uuid.UUID(job_id), doc_id, trace_id, *ids, *accepted, json.dumps(kept), *basis)
        return doc_id

    async def prepare_put(self, job_id: str, sha256: str, size: int) -> None:
        async with self._connection() as conn:
            updated = await conn.execute("""
                UPDATE pipeline_job SET reservation_sha256 = $2, reservation_bytes = $3, reservation_put_started_at = clock_timestamp()
                WHERE job_id = $1 AND job_type = 'ingest' AND job_status = 'reserved'
                  AND reservation_intake_id IS NOT NULL AND reservation_put_started_at IS NULL
            """, uuid.UUID(job_id), sha256, size)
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
                                   job.object_version, job.sha256, job.trace_id, bool(job.requires_review))

    async def record_intake(self, job: Job, *, source_type: str, detail: dict[str, Any], ip: str | None) -> None:
        """Retry only the PostgreSQL transaction for the exact object already stored."""
        loop = asyncio.get_running_loop()
        deadline = None
        for delay in (*RETRY_DELAYS_S, None):
            try:
                if self.conn is not None and connection_lost(self.conn):
                    # The old session released its lock. A recovery may have won before this retry.
                    if deadline is None:
                        deadline = loop.time() + sum(RETRY_DELAYS_S)
                    async with asyncio.timeout_at(deadline):
                        async with self.pool.acquire() as conn, advisory_lock(conn, JOB_LOCK, job.job_id) as held:
                            if not held:
                                raise asyncpg.LockNotAvailableError("Reservation locked")
                            try:
                                return await PgIntake(self.pool, conn).finalize_intake(job, source_type, detail, ip)
                            except ReservationChanged:
                                break
                return await self.finalize_intake(job, source_type, detail, ip)
            except asyncpg.UniqueViolationError:
                if await self.confirmed(job):
                    return
                raise
            except TRANSIENT:
                if deadline is None:
                    deadline = loop.time() + sum(RETRY_DELAYS_S)
                if delay is None:
                    break
                if self.conn is not None and connection_lost(self.conn):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    delay = min(delay, remaining)
                await asyncio.sleep(delay)
        raise ApiError(503, "SERVICE_UNAVAILABLE", "접수를 기록하지 못했습니다. 잠시 뒤 다시 올려 주세요.")

    async def finalize_intake(self, job: Job, source_type: str, detail: dict[str, Any], ip: str | None,
                              *, via: str | None = None, expected=None) -> None:
        """감사는 사람이 한 일 그대로: 빌더의 발행은 `doc_upload` 대신 `builder_publish` 한 줄(16차 104 · 106줄), 끊긴 접수를 대조가 확정할 때도."""
        is_builder = source_type == BUILDER
        via = via or (BUILDER if is_builder else BATCH if is_batch(uuid.UUID(job.intake_id)) else "upload")
        async with self._connection() as conn, conn.transaction():
            jid, iid, actor = uuid.UUID(job.job_id), uuid.UUID(job.intake_id), uuid.UUID(job.uploader)
            row = await conn.fetchrow(RESERVED_SQL + " FOR UPDATE", jid)
            if row is None:
                if await self._confirmed(conn, job):
                    return
                raise ReservationChanged("예약한 작업 행이 없습니다")
            if (expected is not None and row != expected) or not row["reservation_put_started_at"]:
                raise ReservationChanged("확정할 작업 예약이 변경됐습니다")
            identity = {
                "doc_lineage_key": job.doc_id, "trace_id": job.trace_id, "reservation_intake_id": iid,
                "reservation_uploaded_by": actor, "reservation_source_type": source_type,
                "reservation_warnings": job.warnings, "reservation_requires_review": bool(job.requires_review),
                "reservation_source_format": job.source_format, "reservation_sha256": job.sha256,
            }
            if any(row[key] != value for key, value in identity.items()):
                raise ReservationChanged("확정할 작업 예약이 일치하지 않습니다")
            await conn.execute("""
                INSERT INTO document_intake (intake_id, kind, via, doc_lineage_key, sync_quarter, source_type, object_uri,
                    object_version_id, file_hash, uploaded_by, trace_id, warnings, requires_review, source_format)
                VALUES ($1, 'ingest', $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            """, iid, via, job.doc_id, quarter(datetime.now(KST)), source_type, job.object_uri, job.object_version,
                job.sha256, actor, job.trace_id, job.warnings, bool(job.requires_review),
                job.source_format)
            await conn.execute("""
                UPDATE pipeline_job SET job_status = 'pending', intake_id = $2,
                    reservation_intake_id = NULL, reservation_uploaded_by = NULL, reservation_source_type = NULL,
                    reservation_warnings = NULL, reservation_requires_review = NULL, reservation_source_format = NULL,
                    reservation_sha256 = NULL, reservation_bytes = NULL, reservation_put_started_at = NULL
                WHERE job_id = $1
            """, jid, iid)
            await audit.record(conn, "builder_publish" if is_builder else "doc_upload", actor, None, detail, ip)

    async def acl_denied(self, actor, detail: dict[str, Any], ip: str | None, trace_id: str) -> None:
        """올리기 권한 거부 감사(상태를 바꾸지 않는 기록이라 쓰지 못해도 진행, audit.try_record)."""
        await audit.try_record(self.pool, trace_id, "acl_denied", actor, None, detail, ip)

    async def get(self, job_id: str) -> Job | None:
        """작업(진행 중) → 작업 결과(끝남) → 판 순서로 읽음(§3.3). `reserved` 는 아직 `job_id` 를 돌려주기 전이라 없는 것으로 봄."""
        try:
            jid = uuid.UUID(job_id)
        except ValueError:
            return None
        # v2.2 cannot retain receipt warnings. The v2.3 default also gives
        # existing receipts an empty array when the column is first added.
        warnings = "i.warnings" if await self.pool.fetchval(HAS_WARNINGS_SQL) else "NULL::text[]"
        if row := await self.pool.fetchrow(ACTIVE_JOB_SQL.format(warnings=warnings), jid, MARKDOWN):
            if row["job_status"] == "reserved":
                return None
            return Job(job_id, _str(row["uploaded_by"]), row["doc_lineage_key"], row["object_uri"], row["object_version_id"],
                       row["file_hash"], _str(row["intake_id"]), status="accepted" if row["job_status"] == "pending" else "processing",
                       queue_position=row["ahead"], accepted_at=_kst(row["created_at"]),
                       warnings=row["warnings"] or [], trace_id=row["trace_id"], source_format=row["source_format"])
        row = await self.pool.fetchrow(RESULT_SQL.format(warnings=warnings, head=HEAD_CHARS), jid)
        if not row:
            return None  # 없거나 작업 결과 보관 기간이 지남(retention_policy.job_result_keep_days, 기본 90일)
        outcome, vs = row["outcome"], row["version_status"]
        if outcome == "done":  # 판의 지금 상태. 게시 뒤 대체되어 archived 여도 published
            status = "pending_review" if vs == "pending_review" else "rejected" if vs in (None, "rejected") else "published"
        else:
            status = "skipped" if outcome == "skipped" else "failed"  # abandoned 도 failed(+ 결과 코드)
        errors = (row["error_message"] or row["result_code"] or "").split() if status == "failed" else []
        return Job(job_id, _str(row["uploaded_by"]), row["doc_lineage_key"], row["object_uri"], row["object_version_id"],
                   row["file_hash"], _str(row["intake_id"]), status=status, doc_version=row["doc_version"],
                   version_id=_str(row["version_id"]), errors=errors, accepted_at=_kst(row["created_at"] or row["finished_at"]),
                   finished_at=_kst(row["finished_at"]), warnings=[*dict.fromkeys([*(row["warnings"] or []), *(row["convert_warnings"] or [])])], trace_id=row["trace_id"],
                   source_format=row["source_format"],
                   replaces_doc_id=own_header(row["published_rule"], row["doc_lineage_key"]).get(REPLACES_KEY),
                   version_head=row.get("version_head"))

    async def reject_reason(self, job: Job) -> str | None:
        """반려 사유는 올린 본인이 그 문서와 반려 판 머리말을 지금 볼 수 있을 때만 읽음(업로드 명세 4.1)."""
        if job.status != "rejected" or not job.version_id:
            return None
        return await audit.reject_reason(self.pool, uuid.UUID(job.version_id))
