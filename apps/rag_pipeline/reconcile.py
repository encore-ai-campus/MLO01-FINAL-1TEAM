"""원천 판과 비교해 오래된 업로드 예약을 확인합니다. 일반 원본 대조의 비교 함수는 아래에 둡니다."""
import asyncio
import logging
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from time import monotonic
from typing import NamedTuple

from rag_pipeline.config import DEFAULT_RECONCILE_PERIOD_S, DEFAULT_RECONCILE_STALE_MINUTES
from rag_pipeline.intake_store import RESERVED_SQL, S3_IO_TIMEOUT_S, Job, PgIntake
from rag_pipeline.reservation_locks import JOB_LOCK, RECONCILE_LOCK, advisory_lock, connection_lost
from rag_pipeline.storage import OriginalStore, UploadReservation, original_key, storage_error_name
from rag_shared.current_version import KST

log = logging.getLogger(__name__)
RECONCILE_PERIOD_S = DEFAULT_RECONCILE_PERIOD_S
RECONCILE_STALE_MINUTES = DEFAULT_RECONCILE_STALE_MINUTES
# 저장을 시작하고 이만큼 지나도 S3 에 원본이 없으면 포기(16차 3절 #5). 저장 한 번이 재시도까지 합쳐 걸리는 시간(기본값으로 140초)보다 길어야 함
PUT_LOST_AFTER = timedelta(minutes=60)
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
    if ref is None:
        started = row["reservation_put_started_at"]
        if started is None:
            await intake.abandon(job_id, doc_id, "OPS:RAW_PUT_NOT_STARTED", original_trace, expected=row)
        elif datetime.now(KST) - started > PUT_LOST_AFTER:
            await intake.abandon(job_id, doc_id, "OPS:RAW_PUT_UNKNOWN", original_trace, expected=row)
        else:
            log.warning("결과를 확인할 수 없는 저장의 원본이 아직 없습니다",
                        extra={"event": "ingest.reconcile_put_unknown", "trace_id": original_trace,
                               "code": "OPS:RAW_PUT_UNKNOWN"})
        return
    job = Job(job_id, str(row["reservation_uploaded_by"]), doc_id, ref.uri, ref.version_id,
              row["reservation_sha256"], intake_id, warnings=row["reservation_warnings"], trace_id=original_trace,
              requires_review=bool(row["reservation_requires_review"]), source_format=row["reservation_source_format"])
    detail = {"via": "reconcile", "trace_id": original_trace, "reconcile_trace_id": cycle, "intake_id": intake_id,
              "doc_id": doc_id, "object_key": key, "object_version": ref.version_id, "sha256": job.sha256,
              "reason": "", "warnings": len(job.warnings), "requires_review": job.requires_review,
              "source_format": job.source_format}
    await intake.finalize_intake(job, row["reservation_source_type"], detail, None, via="reconcile", expected=row)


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


class RawObject(NamedTuple):
    """원천 버킷의 현재 객체(지운 표시가 아닌 가장 최근 판)."""
    key: str
    version_id: str | None  # 버전 관리를 끈 저장소면 None


class Registered(NamedTuple):
    """적재 큐에 접수된 원본 한 행. 지움 요청도 한 행(`is_deleted`)으로 쌓임."""
    key: str
    version_id: str | None
    is_deleted: bool = False


def diff_sources(objects: Iterable[RawObject], registered: Iterable[Registered]
                 ) -> tuple[list[RawObject], list[str]]:
    """(추가 요청, 지움 요청 키). `registered` 는 등록한 순서대로(키마다 마지막 행이 그 키의 지금 상태).
    - 추가: 버킷의 현재 판이 그 키의 마지막 행의 판과 다르거나 마지막 행이 지움(지운 뒤 다시 나타난 것도).
      예전에 등록했던 판으로 돌아간 경우도 추가: 예전 이력으로 건너뛰지 않고 PG 를 버킷에 다시 맞춤(백엔드 결정 2026-12-02, #66 리뷰.
      더 새 판이 지워졌을 때만 생기는 운영자 직접 조작이고, 16차 3절 #6 이 이런 조작을 대조가 다시 맞추게 정함)
    - 지움: 목록에서는 살아 있는데 버킷에서는 지워짐
    ponytail: 버전 관리를 끈 저장소(판 None)는 같은 키를 고쳐 올려도 찾지 못함. 운영 버킷은 버전 관리를 켬(재설계 v0.6 2.1 표)."""
    last = {row.key: row for row in registered}
    current = {o.key: o for o in objects}
    to_add = [o for key, o in sorted(current.items())
              if key not in last or last[key].is_deleted or last[key].version_id != o.version_id]
    to_retire = sorted(key for key, row in last.items() if not row.is_deleted and key not in current)
    return to_add, to_retire
