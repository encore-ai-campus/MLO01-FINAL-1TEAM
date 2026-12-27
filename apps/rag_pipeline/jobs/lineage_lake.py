"""리니지 레이크의 답변 기록을 DB 와 같은 날까지만 둠(계정 `rag_batch`): DB 에서 지운 기록이 레이크에 남지 않게. 문서의 이력은 지우지 않음."""
import asyncio
import os
from datetime import timedelta

from rag_pipeline.config import Config
from rag_pipeline.jobs import JobConfigError, check_or_config_error, job_setting
from rag_pipeline.storage import build_lineage_lake
from rag_pipeline.store_places import PLACES
from rag_shared.current_version import today_kst


async def purge_lineage_lake(conn, tally) -> None:
    """레이크의 자리를 정하지 않은 회사(스트리밍을 켜지 않음)에서는 할 일이 없음. 저장소 값은 다른 저장소 작업과 같은 환경 변수(`Config`)."""
    if not any(os.environ.get(name) for name in PLACES["lineage"][:2]):
        return
    policy = await job_setting(conn, "answer_record")
    try:
        cfg = Config.from_env()
    except KeyError as e:
        raise JobConfigError(f"{e.args[0]} 이 없습니다") from None
    except ValueError as e:
        raise JobConfigError(str(e)) from None
    lake = build_lineage_lake(cfg)
    try:
        await check_or_config_error(lake)
        tally.done = await asyncio.to_thread(lake.delete_answer_runs_before, today_kst() - timedelta(days=policy.keep_days))
    finally:
        lake.close()
