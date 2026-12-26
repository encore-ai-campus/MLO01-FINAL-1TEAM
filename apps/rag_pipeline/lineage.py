"""문서 이력의 기록(`doc_lineage_event`): 다른 표에 남지 않는 일만 적음. 지금은 바뀐 사전으로 청크를 다시 매긴 것 하나.

사전을 누가 고쳤는지는 이벤트 로그(`dict_update`)에 있어 여기에 적지 않음. 팩 설치와 법령 적재의 다시 매김은 `data_sync_log` 에 있음.
"""
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager

from rag_pipeline.jobs import Tally

log = logging.getLogger(__name__)

RETAGGED_SQL = """
INSERT INTO doc_lineage_event (doc_lineage_key, stage, outcome, metrics_json) VALUES ('system/retag', 'retagged_batch', $1, $2::jsonb)
"""


@asynccontextmanager
async def retagging(conn, trigger: str, fingerprint: str, tally: Tally) -> AsyncIterator[Callable[[Mapping, int], None]]:
    """이 사전으로 다시 매기는 동안. 끝나면(사전이 또 바뀌어 멈춰도) `tally` 에 더해진 몫을 한 줄로 적음. 부르는 쪽은 판 하나를 고칠 때마다 받은
    함수에 그 판과 고친 청크 수를 넘김. 트랜잭션 밖에서 부름: 적지 못해도 이미 커밋된 일은 그대로임."""
    done, failed, docs = tally.done, tally.failed, set()

    def count(row: Mapping, written: int) -> None:
        tally.done += written
        if written and (doc_id := row.get("doc_id")):  # 법령의 판에는 없음
            docs.add(doc_id)
    try:
        yield count
    finally:
        done, failed = tally.done - done, tally.failed - failed
        if done or failed:
            await _write(conn, "failed" if failed else "ok", {
                "trigger": trigger, "dict_version": fingerprint, "chunks_updated": done, "docs_affected": len(docs), "failed": failed})


async def _write(conn, outcome: str, metrics: dict) -> None:
    try:
        await conn.execute(RETAGGED_SQL, outcome, json.dumps(metrics))
    except Exception as e:  # noqa: BLE001  표가 없는 옛 DB · 끊긴 연결도 원래 일을 실패로 만들지 않음
        log.warning("문서 이력을 쓰지 못함", extra={"event": "lineage.write_failed", "code": getattr(e, "sqlstate", None) or type(e).__name__})
