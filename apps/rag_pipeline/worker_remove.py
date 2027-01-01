"""밖에서 원본이 지워진 문서를 내리는 작업(`delete`, 16차 172줄). 대조(`original_reconcile`)가 접수한 뒤 바뀐 것이 있을 수 있어 저장소와 문서를 다시 봄."""
import asyncio
from collections.abc import Mapping

from rag_pipeline.config import DEFAULT_S3_IO_TIMEOUT_S
from rag_pipeline.index_dictionary import lock_dictionary
from rag_pipeline.job_setting import JobError, job_policy
from rag_pipeline.publish import retire
from rag_pipeline.server_check import ORIGINAL
from rag_pipeline.storage import Removal, StorageError, is_unpinned, store_error_code
from rag_shared import audit
from rag_shared.current_version import today_kst
from rag_shared.review_tasks import reject_pending

ORIGINALS_SQL = """
SELECT intake_id, object_version_id FROM document_intake
WHERE kind = 'ingest' AND doc_lineage_key = $1 AND object_version_id IS NOT NULL AND original_gone_at IS NULL
"""
CURRENT_SQL = """
SELECT d.current_version_id, v.source_intake_id, v.effective_to FROM document d LEFT JOIN document_version v ON v.version_id = d.current_version_id
WHERE d.doc_id = $1 FOR UPDATE OF d
"""
PENDING_SQL = "SELECT version_id, source_intake_id FROM document_version WHERE doc_id = $1 AND version_status = 'pending_review'"
GONE_SQL = "UPDATE document_intake SET original_gone_at = now() WHERE intake_id = ANY($1::uuid[]) AND original_gone_at IS NULL"


async def _check_removed(store, doc_id: str, version_id: str, timeout_s: float) -> Removal | None:
    try:
        async with asyncio.timeout(timeout_s):
            return await asyncio.to_thread(store.removed, doc_id, version_id)
    except (StorageError, TimeoutError) as exc:
        raise JobError(store_error_code(exc)) from None


async def _removed(worker, conn, doc_id: str) -> dict:
    """그 문서의 접수 가운데 원본이 지금 없는 것 → 지운 흔적."""
    timeout_s = DEFAULT_S3_IO_TIMEOUT_S if getattr(worker, "s3_io_timeout_s", None) is None else worker.s3_io_timeout_s
    gone = {}
    for row in await conn.fetch(ORIGINALS_SQL, doc_id):
        if is_unpinned(row["object_version_id"]):
            continue
        removal = await _check_removed(worker.original_store, doc_id, row["object_version_id"], timeout_s)
        if removal is not None:
            gone[row["intake_id"]] = removal
    return gone


async def run_remove(worker, conn, job) -> None:
    worker.servers.require(ORIGINAL)
    gone = await _removed(worker, conn, job.lineage)
    async with conn.transaction():
        await lock_dictionary(conn)
        current = await conn.fetchrow(CURRENT_SQL, job.lineage)
        policy = await job_policy(conn, "original_reconcile", getattr(worker, "last_policy", {}), job.trace_id)
        if not policy.close_removed:
            raise JobError("SKIP:STATE_CHANGED")
        if current is None or current["current_version_id"] is None:  # 그 사이 관리자가 내림
            raise JobError("SKIP:STATE_CHANGED")
        if current["current_version_id"] != job.target_version_id:
            raise JobError("SKIP:SUPERSEDED")
        if current["source_intake_id"] not in gone:  # 원본이 돌아옴
            raise JobError("SKIP:STATE_CHANGED")
        await retire(conn, job.lineage, job.target_version_id, end=today_kst())
        await _reject_pending(conn, job.lineage, gone)
        marked = [intake_id for intake_id, removal in gone.items() if removal.marker is None]
        await conn.execute(GONE_SQL, marked)
        await audit.record(conn, "doc_unpublish", None, None, _detail(job, current, gone[current["source_intake_id"]], len(marked)), None)
        await worker._finish(conn, job, "done", None, job.target_version_id)


async def _reject_pending(conn, doc_id: str, gone: Mapping) -> None:
    """검수를 기다리는 판은 그 원본도 없을 때만 닫음. 남은 글을 버릴 까닭이 없음."""
    for row in await conn.fetch(PENDING_SQL, doc_id):
        if row["source_intake_id"] in gone:
            await reject_pending(conn, doc_id, row["version_id"])


def _detail(job, current: Mapping, removal: Removal, marked: int) -> dict:
    """흔적 없이 없어진 판은 없다고 적음(`original_gone_at`): 다음 업로드가 "더 새 판"에 막히지 않고 워커의 시작 확인을 지남. 표시가 덮은 판은 저장소에 아직 있어 적지 않음."""
    end = current["effective_to"]
    return {"trigger": "original_removed", "doc_id": job.lineage, "version_id": str(job.target_version_id), "intake_id": str(job.intake_id),
            "object_version": job.object_version, "marker": removal.marker is not None, "originals_gone": marked,
            "before": {"effective_to": end and end.isoformat()}, "trace_id": job.trace_id}
