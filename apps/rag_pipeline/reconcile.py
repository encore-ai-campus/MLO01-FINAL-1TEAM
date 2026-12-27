"""원천 판과 비교해 오래된 업로드 예약을 확인합니다. 일반 원본의 대조는 `original_reconcile`."""
import asyncio
import logging
import uuid
from time import monotonic

from rag_pipeline.builder_upload import BUILDER
from rag_pipeline.config import DEFAULT_RECONCILE_PERIOD_S, DEFAULT_RECONCILE_STALE_MINUTES
from rag_pipeline.intake_store import BATCH, RESERVED_SQL, S3_IO_TIMEOUT_S, Job, PgIntake
from rag_pipeline.reservation_locks import JOB_LOCK, RECONCILE_LOCK, advisory_lock, connection_lost
from rag_pipeline.storage import OriginalStore, UploadReservation, original_key, storage_error_name
from rag_shared import metrics

log = logging.getLogger(__name__)
RECONCILE_PERIOD_S = DEFAULT_RECONCILE_PERIOD_S
RECONCILE_STALE_MINUTES = DEFAULT_RECONCILE_STALE_MINUTES
DUE_JOB_IDS = """
SELECT job_id FROM pipeline_job WHERE job_type = 'ingest' AND job_status = 'reserved'
 AND reservation_intake_id IS NOT NULL
 AND coalesce(reservation_put_started_at, created_at) < statement_timestamp() - make_interval(mins => $1::int)
 ORDER BY created_at, job_id
"""
RESERVED_DUE_SQL = RESERVED_SQL + """
 AND reservation_intake_id IS NOT NULL
 AND coalesce(reservation_put_started_at, created_at) < statement_timestamp() - make_interval(mins => $2::int)
"""


async def reconcile_reservations(
    pool,
    original_store: OriginalStore,
    *,
    stale_minutes: int | None = None,
    s3_io_timeout_s: float | None = None,
) -> None:
    minutes = RECONCILE_STALE_MINUTES if stale_minutes is None else stale_minutes
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
        raise ValueError(f"RECONCILE_STALE_MINUTES: 1 이상 정수여야 합니다 ({minutes!r})")
    cycle = f"reconcile-{uuid.uuid4().hex}"
    async with pool.acquire() as conn, advisory_lock(conn, RECONCILE_LOCK, "reconcile") as owns_cycle:
        if not owns_cycle:
            return
        ids = await conn.fetch(DUE_JOB_IDS, minutes)
        intake = PgIntake(pool, conn)
        for item in ids:
            job_id = str(item["job_id"])
            try:
                async with advisory_lock(conn, JOB_LOCK, job_id) as owns_job:
                    if not owns_job:
                        continue
                    row = await conn.fetchrow(RESERVED_DUE_SQL, item["job_id"], minutes)
                    if row is not None:
                        metrics.reconcile_found("reservation")
                        kwargs = {"s3_io_timeout_s": s3_io_timeout_s} if s3_io_timeout_s is not None else {}
                        await _reconcile_one(intake, original_store, row, cycle, **kwargs)
            except Exception as exc:
                log.warning("예약 대조를 완료하지 못했습니다",
                            extra={"event": "ingest.reconcile_unverified", "trace_id": cycle, "code": storage_error_name(exc)})
                if connection_lost(conn):
                    return


async def _reconcile_one(
    intake,
    original_store: OriginalStore,
    row,
    cycle,
    *,
    s3_io_timeout_s: float | None = None,
) -> None:
    doc_id, original_trace = row["doc_lineage_key"], row["trace_id"]
    job_id, intake_id = str(row["job_id"]), str(row["reservation_intake_id"])
    key = original_key(doc_id)
    timeout_s = S3_IO_TIMEOUT_S if s3_io_timeout_s is None else s3_io_timeout_s
    deadline = monotonic() + timeout_s
    reservation = UploadReservation(
        intake_id=intake_id,
        uploaded_by=str(row["reservation_uploaded_by"]),
        size=row["reservation_bytes"],
        sha256=row["reservation_sha256"],
    )
    async with asyncio.timeout(timeout_s):
        ref = await asyncio.to_thread(original_store.find_reserved, doc_id, reservation, deadline=deadline)
    if ref is None:  # 저장 한 번은 이 시각 전에 끝남(`Config` 가 시작 때 봄) → 포기(16차 3절 #5)
        code = "OPS:RAW_PUT_NOT_STARTED" if row["reservation_put_started_at"] is None else "OPS:RAW_PUT_UNKNOWN"
        await intake.abandon(job_id, doc_id, code, original_trace, expected=row)
        return
    job = Job(job_id, str(row["reservation_uploaded_by"]), doc_id, ref.uri, ref.version_id,
              row["reservation_sha256"], intake_id, warnings=row["reservation_warnings"], trace_id=original_trace,
              requires_review=bool(row["reservation_requires_review"]), source_format=row["reservation_source_format"])
    detail = {"via": "reconcile", "trace_id": original_trace, "reconcile_trace_id": cycle, "intake_id": intake_id,
              "doc_id": doc_id, "object_key": key, "object_version": ref.version_id, "sha256": job.sha256,
              "reason": "", "warnings": len(job.warnings), "requires_review": job.requires_review,
              "source_format": job.source_format, **({"source_origin": BUILDER} if row["reservation_source_type"] == BUILDER else {})}
    via = BATCH if row["reservation_intake_id"].version == 5 else "reconcile"  # 이관한 것은 워커가 분류를 읽을 수 있게 그 길로
    await intake.finalize_intake(job, row["reservation_source_type"], detail, None, via=via, expected=row)


async def watch_reservations(
    pool,
    original_store: OriginalStore,
    *,
    period_s: float | None = None,
    stale_minutes: int | None = None,
    s3_io_timeout_s: float | None = None,
) -> None:
    kwargs: dict[str, int | float] = {}
    if stale_minutes is not None:
        kwargs["stale_minutes"] = stale_minutes
    if s3_io_timeout_s is not None:
        kwargs["s3_io_timeout_s"] = s3_io_timeout_s
    while True:
        await asyncio.sleep(RECONCILE_PERIOD_S if period_s is None else period_s)
        try:
            await reconcile_reservations(pool, original_store, **kwargs)
        except Exception as exc:
            log.warning("예약 대조 주기를 완료하지 못했습니다",
                        extra={"event": "ingest.reconcile_cycle_failed", "code": storage_error_name(exc)})
