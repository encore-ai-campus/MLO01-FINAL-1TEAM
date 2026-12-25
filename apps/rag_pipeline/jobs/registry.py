"""작업 이름 → 함수 · DB 계정 · 시간 상한. 작업을 더할 때 `JOBS` 에 한 줄. 언제 도는지는 `apps/batch_dags/schedule.py`."""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from rag_pipeline.jobs import cleanup, expiry, overdue, retag

PIPELINE, BATCH = "rag_pipeline", "rag_batch"
DEFAULT_LIMIT_S = 2 * 3600.0


@dataclass(frozen=True)
class Job:
    run: Callable[..., Awaitable[None]]  # (conn, tally)
    account: str
    limit_s: float = DEFAULT_LIMIT_S


JOBS: dict[str, Job] = {
    "expire_due": Job(expiry.expire_due, PIPELINE),
    "quarterly_overdue": Job(overdue.quarterly_overdue, PIPELINE),
    "retag": Job(retag.retag, PIPELINE),
    "purge_chunks": Job(cleanup.purge_chunks, BATCH),
    "purge_job_results": Job(cleanup.purge_job_results, BATCH),
    "purge_rate_counters": Job(cleanup.purge_rate_counters, BATCH),
    "ensure_partitions": Job(cleanup.ensure_partitions, BATCH),
    "prune_graph": Job(cleanup.prune_graph, BATCH),
    "maintain": Job(cleanup.maintain, BATCH, cleanup.MAINTAIN_LIMIT_S),
}
