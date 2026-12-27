"""리니지 레이크의 답변 기록을 DB 와 같은 날까지만 둠(계정 `rag_batch`): DB 에서 지운 기록이 S3 에 남지 않게. 문서의 이력은 지우지 않음."""
import asyncio
import os
from datetime import timedelta

from rag_pipeline.jobs import job_config, job_setting
from rag_pipeline.storage import build_lineage_lake
from rag_shared.current_version import today_kst


async def purge_lineage_lake(conn, tally) -> None:
    """버킷을 정하지 않은 회사(스트리밍을 켜지 않음)에서는 할 일이 없음. S3 값은 다른 저장소 작업과 같은 환경 변수(`Config`)."""
    if not os.environ.get("LINEAGE_LAKE_BUCKET"):
        return
    policy = await job_setting(conn, "answer_record")
    cfg = job_config()
    lake = build_lineage_lake(cfg, cfg.lineage_lake_bucket)
    try:
        tally.done = await asyncio.to_thread(lake.delete_answer_runs_before, today_kst() - timedelta(days=policy.keep_days))
    finally:
        lake.close()
