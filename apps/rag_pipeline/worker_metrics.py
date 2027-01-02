"""워커의 지표: 자기 포트로 `/metrics` 를 열고, DB 의 수(큐 · 검수 · 체크포인트 · 정합)는 대조와 같은 주기로, 낡은 문서는 매시간 읽음(architecture.md 7.5).

모으는 쪽이 읽을 때마다 DB 를 보지 않음. 워커 프로세스가 여럿이면 저마다 같은 수를 내므로 더하지 않고 `max` 로 봄.
"""
import asyncio
import logging
from collections.abc import Awaitable
from datetime import datetime, time
from time import monotonic

from rag_pipeline.chunk_history import NONCURRENT_DOCS_SQL
from rag_pipeline.config import Config
from rag_shared import metrics
from rag_shared.current_version import KST, current_predicate, today_kst
from rag_pipeline.swap_gate import IN_PROGRESS
from rag_shared.policy_settings import read_policy
from rag_shared.review_cycle import add_months, review_overdue, reviewed_before
from rag_shared.sql import render
from rag_shared.version_header import HEAD_CHARS

log = logging.getLogger(__name__)
UNVERIFIED_PERIOD_S = 3600.0  # 매시간(documents.md 5절). 날짜로만 정해져 하루에 한 번만 바뀌는데 문서마다 머리말을 읽어 비쌈
QUEUE_STATUSES = ("reserved", "pending", "processing")  # pipeline_job.job_status 의 CHECK. 끝난 것(failed 등)은 `pipeline_documents_total`
QUEUE_SQL = "SELECT job_status, count(*) FROM pipeline_job GROUP BY job_status"
TASK_TYPES = ("doc_classify", "quarterly_overdue", "knowledge_candidate", "dict_candidate", "ontology_candidate", "law_impact", "dept_recommend")  # review_task.task_type 의 CHECK
TASKS_SQL = "SELECT task_type, count(*) FROM review_task WHERE status = 'pending' GROUP BY task_type"
# 팩 설치의 기록은 이름에 팩의 해시가 들어가 `other` 로 모음(가장 최근 것). 쪼개는 숫자의 기록은 작업이 아니라 뺌
CHECKPOINTS_SQL = """
SELECT CASE WHEN pipeline_name IN ('retag', 'dictionary-applied', 'llm_candidates', 'embedding-swap', 'original-reconcile') THEN pipeline_name
            WHEN starts_with(pipeline_name, 'parquet_archive_') THEN 'archive_quarters' ELSE 'other' END,
       extract(epoch FROM now() - max(last_processed_at))::float8
FROM pipeline_checkpoint WHERE pipeline_name <> 'index-profile' GROUP BY 1
"""
# 검수 대기는 관리 화면 알림과 같은 수(documents.md 5절). 멈춘 작업은 $1 분 넘게 처리 중인 것
COUNTS_SQL = """
SELECT (SELECT coalesce(extract(epoch FROM now() - min(created_at)), 0)::float8 FROM pipeline_job WHERE job_status = 'pending') AS oldest_pending_s,
       (SELECT count(*) FROM pipeline_job
        WHERE job_status = 'processing' AND locked_at < now() - make_interval(mins => $1)) AS stuck,
       (SELECT count(*) FROM document WHERE is_admin_review_needed) AS pending_review,
       (SELECT (metadata_json->>'held')::int FROM pipeline_checkpoint WHERE pipeline_name = 'original-reconcile') AS originals_held,
       (SELECT (metadata_json->>'unregistered')::int FROM pipeline_checkpoint WHERE pipeline_name = 'original-reconcile') AS originals_unknown,
       (SELECT extract(epoch FROM now() - (metadata_json->>'stopped_at')::timestamptz)::float8 FROM pipeline_checkpoint
        WHERE pipeline_name = 'embedding-swap' AND metadata_json->>'status' = ANY($2)) AS swap_s
"""
# documents.md 5절: 포인터가 active 가 아닌 판을 가리킴 · 현행 청크가 없음 · 현행이 아닌 판의 청크가 대조 주기($1 초)를 넘겨 남음
INCONSISTENT_SQL = f"""
SELECT count(*) FROM document d LEFT JOIN document_version v ON v.version_id = d.current_version_id
WHERE (d.current_version_id IS NOT NULL AND v.version_status IS DISTINCT FROM 'active')
   OR (d.current_version_id IS NOT NULL
       AND NOT EXISTS (SELECT FROM chunk c WHERE c.doc_id = d.doc_id AND c.version_id = d.current_version_id))
   OR (d.updated_at < now() - make_interval(secs => $1) AND d.doc_id IN ({NONCURRENT_DOCS_SQL}))
"""
# 가장 짧은 주기로는 기한이 지났을 현행 문서. 나머지 문서의 원문은 읽지 않음
MAYBE_UNVERIFIED_SQL = """
SELECT d.doc_type, d.last_verified_at, v.source_intake_id, v.created_at, left(v.raw_markdown, {head}) AS head
FROM document d JOIN document_version v ON v.doc_id = d.doc_id AND {current}
WHERE greatest(d.last_verified_at, v.created_at) < {before}
"""


async def read_unverified(pool) -> dict:
    """`unverified` 배지가 붙는 현행 문서의 수(배지와 같은 계산). 머리말 수천 개를 읽는 동안 연결을 쥐거나 작업을 막지 않음."""
    today = today_kst()
    async with pool.acquire() as conn:
        cycle = await read_policy(conn, "document_review_cycle")
        before = datetime.combine(reviewed_before(cycle, add_months(today.replace(day=1), 1)), time(), KST)
        sql, args = render(MAYBE_UNVERIFIED_SQL, head=HEAD_CHARS, current=current_predicate(today), before=before)
        rows = await conn.fetch(sql, *args)
    return {"unverified": await asyncio.to_thread(lambda: sum(review_overdue(row, cycle, today) for row in rows))}


async def read_counts(pool, *, stale_minutes: int, period_s: float) -> dict:
    async with pool.acquire() as conn:
        return {"queue": dict.fromkeys(QUEUE_STATUSES, 0) | dict(await conn.fetch(QUEUE_SQL)),
                "checkpoint_age_s": dict(await conn.fetch(CHECKPOINTS_SQL)),
                **await conn.fetchrow(COUNTS_SQL, stale_minutes, list(IN_PROGRESS)),
                "review_tasks": dict.fromkeys(TASK_TYPES, 0) | dict(await conn.fetch(TASKS_SQL)),
                "inconsistent": await conn.fetchval(INCONSISTENT_SQL, period_s)}


async def _refresh(reading, read: Awaitable[dict], *, limit_s: float, fresh_s: float) -> bool:
    """못 읽으면 앞의 수를 내지 않고 False."""
    try:
        async with asyncio.timeout(limit_s):
            reading.put(await read, fresh_s)
        return True
    except Exception as exc:
        reading.forget()
        log.warning("지표로 낼 DB 의 수를 읽지 못함", extra={"event": "metrics.unavailable", "code": type(exc).__name__})
        return False


async def watch_counts(pool, *, period_s: float, stale_minutes: int) -> None:
    """읽는 일이 멈춰도 두 주기 뒤에는 내지 않음. 낡은 문서는 `UNVERIFIED_PERIOD_S` 마다, 못 읽었으면 다음 주기에 다시.
    한 루프가 차례로 읽어 연결을 하나만 씀."""
    unverified_at = 0.0
    while True:
        await _refresh(metrics.db_counts, read_counts(pool, stale_minutes=stale_minutes, period_s=period_s), limit_s=period_s, fresh_s=2 * period_s)
        if monotonic() >= unverified_at and await _refresh(metrics.unverified, read_unverified(pool), limit_s=period_s,
                                                           fresh_s=2 * max(UNVERIFIED_PERIOD_S, period_s)):
            unverified_at = monotonic() + UNVERIFIED_PERIOD_S
        await asyncio.sleep(period_s)


def start_metrics(pool, cfg: Config) -> list[asyncio.Task]:
    """포트를 열고 DB 의 수를 읽기 시작함. 포트를 못 열어도(한 서버에 워커 둘) 워커는 그대로 돎."""
    if cfg.worker_metrics_port == 0:
        return []
    try:
        metrics.serve_worker(cfg.worker_metrics_port, cfg.worker_metrics_address)
    except OSError as exc:
        log.warning("워커의 지표 포트를 열지 못함", extra={"event": "metrics.unavailable", "code": type(exc).__name__})
        return []
    return [asyncio.create_task(watch_counts(pool, period_s=cfg.reconcile_period_s, stale_minutes=cfg.reconcile_stale_minutes))]
