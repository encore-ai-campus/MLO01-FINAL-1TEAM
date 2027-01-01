"""리니지 레이크의 답변 기록을 DB 와 같은 날까지만 둠(계정 `rag_batch`): DB 에서 지운 기록이 레이크에 남지 않게. 문서의 이력은 지우지 않음."""
import asyncio
import os
from datetime import timedelta

from rag_pipeline.jobs import check_or_config_error, job_config, job_setting
from rag_pipeline.storage import build_lineage_lake
from rag_pipeline.store_places import PLACES
from rag_shared.current_version import today_kst


def has_lake() -> bool:
    """레이크의 자리를 정하지 않은 회사(스트리밍을 켜지 않음)에서는 레이크의 작업이 할 일이 없음."""
    return any(os.environ.get(name) for name in PLACES["lineage"][:2])


async def purge_lineage_lake(conn, tally) -> None:
    """저장소 값은 다른 저장소 작업과 같은 환경 변수(`Config`)."""
    if not has_lake():
        return
    policy = await job_setting(conn, "answer_record")
    lake = build_lineage_lake(job_config())
    try:
        await check_or_config_error(lake)
        tally.done = await asyncio.to_thread(lake.delete_answer_runs_before, today_kst() - timedelta(days=policy.keep_days))
    finally:
        lake.close()
