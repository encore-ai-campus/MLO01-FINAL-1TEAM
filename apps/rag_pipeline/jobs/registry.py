"""작업 이름 → 함수 · DB 계정 · 시간 상한. 작업을 더할 때 `JOBS` 에 한 줄. 언제 도는지는 `apps/batch_dags/schedule.py`."""
from argparse import ArgumentParser
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from rag_pipeline.jobs import accounts, archive, audit_report, candidates, cleanup, expiry, knowledge, lake_compaction, law, lineage_lake, lineage_quarters, offboarding, overdue, retag, swap_backup, training

PIPELINE, BATCH = "rag_pipeline", "rag_batch"
DEFAULT_LIMIT_S = 2 * 3600.0


@dataclass(frozen=True)
class Job:
    run: Callable[..., Awaitable[None]]  # (conn, tally, 명령이 받은 인자)
    account: str
    limit_s: float = DEFAULT_LIMIT_S
    arguments: Callable[[ArgumentParser], None] = lambda parser: None  # 이 작업만 받는 인자
    scheduled: bool = True  # 거짓이면 사람이 부를 때만: 시각 표에 없음
    writes_chunks: bool = field(kw_only=True)  # 조각의 표(`chunk` · `chunk_history` · `law_chunk`)나 그 색인을 쓰는지. 임베딩 모델을 바꾸는 동안 멈춤.
    # `expire_due` 는 지난 판을 다른 표로 옮길 뿐이라 거짓: 다시 임베딩이 문서를 잠그고 판의 번호로 따라감


JOBS: dict[str, Job] = {
    "expire_due": Job(expiry.expire_due, PIPELINE, writes_chunks=False),
    "quarterly_overdue": Job(overdue.quarterly_overdue, PIPELINE, writes_chunks=False),
    "law_sync": Job(law.law_sync, PIPELINE, arguments=law.arguments, writes_chunks=True),
    "knowledge_upkeep": Job(knowledge.knowledge_upkeep, PIPELINE, writes_chunks=False),
    "purge_offboarded": Job(offboarding.purge_offboarded, PIPELINE, arguments=offboarding.arguments, writes_chunks=True),
    "deactivate_expired": Job(accounts.deactivate_expired, BATCH, writes_chunks=False),
    "purge_login_records": Job(accounts.purge_login_records, BATCH, writes_chunks=False),
    "retag": Job(retag.retag, PIPELINE, writes_chunks=True),
    "llm_candidates": Job(candidates.llm_candidates, PIPELINE, candidates.LIMIT_S, writes_chunks=False),
    "purge_chunks": Job(cleanup.purge_chunks, BATCH, writes_chunks=True),
    "purge_law_chunks": Job(cleanup.purge_law_chunks, BATCH, writes_chunks=True),
    "purge_job_results": Job(cleanup.purge_job_results, BATCH, writes_chunks=False),
    "purge_answer_runs": Job(cleanup.purge_answer_runs, BATCH, writes_chunks=False),
    "purge_answer_pending": Job(cleanup.purge_answer_pending, BATCH, writes_chunks=False),
    "purge_lineage_lake": Job(lineage_lake.purge_lineage_lake, BATCH, writes_chunks=False),
    "compact_lineage_lake": Job(lake_compaction.compact_lineage_lake, BATCH, writes_chunks=False),
    "detach_lineage_quarters": Job(lineage_quarters.detach_lineage_quarters, BATCH, writes_chunks=False),
    "purge_ops_incidents": Job(cleanup.purge_ops_incidents, BATCH, writes_chunks=False),
    "purge_rate_counters": Job(cleanup.purge_rate_counters, BATCH, writes_chunks=False),
    "ensure_partitions": Job(cleanup.ensure_partitions, BATCH, writes_chunks=False),
    "archive_quarters": Job(archive.archive_quarters, BATCH, writes_chunks=False),
    "audit_report": Job(audit_report.audit_report, BATCH, arguments=audit_report.arguments, scheduled=False, writes_chunks=False),
    "prune_graph": Job(cleanup.prune_graph, BATCH, writes_chunks=False),
    "build_training_data": Job(training.build_training_data, PIPELINE, scheduled=False, writes_chunks=False),
    "purge_swap_backup": Job(swap_backup.purge_swap_backup, PIPELINE, writes_chunks=False),
    "maintain": Job(cleanup.maintain, BATCH, cleanup.MAINTAIN_LIMIT_S, cleanup.maintain_arguments, writes_chunks=True),
}
