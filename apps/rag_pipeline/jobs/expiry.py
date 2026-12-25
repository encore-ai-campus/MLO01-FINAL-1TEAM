"""종료일이 지난 현행 판 닫기(경계 계약 4.11, 계정 `rag_pipeline`)."""
import logging

import asyncpg

from rag_pipeline.chunk_history import demote_version_chunks
from rag_pipeline.index_dictionary import lock_dictionary
from rag_shared import audit
from rag_shared.current_version import today_kst

log = logging.getLogger(__name__)

DUE_SQL = """
SELECT d.doc_id FROM document d JOIN document_version v ON v.version_id = d.current_version_id AND v.doc_id = d.doc_id
WHERE v.version_status = 'active' AND v.effective_to < $1 ORDER BY d.doc_id
"""
STILL_DUE_SQL = """
SELECT version_id, effective_to FROM document_version
WHERE doc_id = $1 AND version_id = $2 AND version_status = 'active' AND effective_to < $3 FOR UPDATE
"""


async def expire_document(conn, doc_id: str, today) -> bool:
    """문서 하나를 한 트랜잭션에서 닫음. 잠금 순서는 게시 · 복원 · 5분 대조와 같음(사전 → 문서 행). 그 사이 연장됐으면 False."""
    async with conn.transaction():
        await lock_dictionary(conn)
        current = await conn.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1 FOR UPDATE", doc_id)
        version = await conn.fetchrow(STILL_DUE_SQL, doc_id, current, today)
        if version is None:
            return False
        version_id, end = version["version_id"], version["effective_to"].isoformat()
        await conn.execute("UPDATE document_version SET version_status = 'archived' WHERE version_id = $1", version_id)
        await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", doc_id)
        await demote_version_chunks(conn, doc_id, version_id)
        if not await audit.expiry_recorded(conn, doc_id, version_id, end):
            await audit.record(conn, "doc_expire", None, None, {
                "doc_id": doc_id, "version_id": str(version_id), "effective_to": end, "trigger": "scheduled_expire"}, None)
        return True


async def expire_due(conn, tally) -> None:
    today = today_kst()
    for row in await conn.fetch(DUE_SQL, today):
        try:
            tally.done += await expire_document(conn, row["doc_id"], today)
        except asyncpg.PostgresError as e:
            if conn.is_closed():
                raise
            tally.failed += 1
            log.warning("문서 하나를 닫지 못함", extra={"event": "job.item_failed", "code": e.sqlstate})
