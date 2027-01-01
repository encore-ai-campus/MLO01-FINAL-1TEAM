"""모델 교체 백업을 3일 뒤 저절로 지움(16차 회신 257줄, 계정 `rag_pipeline`). 저장소의 만료 규칙과 같게 교체의 상태를 보지 않음: 백업에는
지운 글의 흔적이 있음. 끝난 교체의 기록도 닫아 다음 교체를 시작할 수 있게 함."""
import asyncio
import os
from datetime import datetime

from rag_pipeline.embedding_swap.steps import close_record
from rag_pipeline.jobs import JobConfigError, check_or_config_error, job_config
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock
from rag_pipeline.storage import build_swap_backup
from rag_pipeline.store_places import PLACES
from rag_pipeline.swap_gate import COMMAND_KEY, KEEP, read_record
from rag_shared.current_version import KST


async def purge_swap_backup(conn, tally) -> None:
    """`done` 은 지운 파일의 수. 자리도 교체 기록도 없는 회사에서는 하는 일이 없음."""
    if not os.environ.get(PLACES["swap"].url):
        record = await read_record(conn)
        if record and record.files and record.status != "closed":
            raise JobConfigError("지울 모델 교체 백업이 있는데 MODEL_SWAP_STORE 가 없습니다")
        return
    store = build_swap_backup(job_config())
    try:
        await check_or_config_error(store)
        tally.done = await asyncio.to_thread(store.delete_before, datetime.now(KST) - KEEP)
        tally.done += await _close_if_over(conn, store)
    finally:
        store.close()


async def _close_if_over(conn, store) -> int:
    async with advisory_lock(conn, RECONCILE_LOCK, COMMAND_KEY) as alone:  # 교체 명령이 돌고 있으면 기록은 다음 날 닫음
        record = await read_record(conn) if alone else None
        return await close_record(conn, store, record) if record and record.is_over else 0
