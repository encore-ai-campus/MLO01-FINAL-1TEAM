"""작업 이름 → 함수 · DB 계정 · 시간 상한. 작업을 더할 때 `JOBS` 에 한 줄. 언제 도는지는 `apps/batch_dags/schedule.py`."""
from argparse import ArgumentParser
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from rag_pipeline.jobs import archive, candidates, cleanup, expiry, law, lineage_lake, offboarding, overdue, retag, training

PIPELINE, BATCH = "rag_pipeline", "rag_batch"
DEFAULT_LIMIT_S = 2 * 3600.0


@dataclass(frozen=True)
class Job:
    run: Callable[..., Awaitable[None]]  # (conn, tally, 명령이 받은 인자)
    account: str
    limit_s: float = DEFAULT_LIMIT_S
    arguments: Callable[[ArgumentParser], None] = lambda parser: None  # 이 작업만 받는 인자
    scheduled: bool = True  # 거짓이면 사람이 부를 때만: 시각 표에 없음


JOBS: dict[str, Job] = {
    "expire_due": Job(expiry.expire_due, PIPELINE),
    "quarterly_overdue": Job(overdue.quarterly_overdue, PIPELINE),
    "law_sync": Job(law.law_sync, PIPELINE, arguments=law.arguments),
    "purge_offboarded": Job(offboarding.purge_offboarded, PIPELINE, arguments=offboarding.arguments),
    "retag": Job(retag.retag, PIPELINE),
    "llm_candidates": Job(candidates.llm_candidates, PIPELINE, candidates.LIMIT_S),
    "purge_chunks": Job(cleanup.purge_chunks, BATCH),
    "purge_law_chunks": Job(cleanup.purge_law_chunks, BATCH),
    "purge_job_results": Job(cleanup.purge_job_results, BATCH),
    "purge_answer_runs": Job(cleanup.purge_answer_runs, BATCH),
    "purge_answer_pending": Job(cleanup.purge_answer_pending, BATCH),
    "purge_lineage_lake": Job(lineage_lake.purge_lineage_lake, BATCH),
    "purge_ops_incidents": Job(cleanup.purge_ops_incidents, BATCH),
    "purge_rate_counters": Job(cleanup.purge_rate_counters, BATCH),
    "ensure_partitions": Job(cleanup.ensure_partitions, BATCH),
    "archive_quarters": Job(archive.archive_quarters, BATCH),
    "prune_graph": Job(cleanup.prune_graph, BATCH),
    "build_training_data": Job(training.build_training_data, PIPELINE, scheduled=False),
    "maintain": Job(cleanup.maintain, BATCH, cleanup.MAINTAIN_LIMIT_S),
}
