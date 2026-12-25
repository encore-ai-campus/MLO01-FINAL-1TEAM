"""닫혔던 문서가 다시 열려 켜진 용어를 그 자리에서 청크에 표시.

질문은 곧바로 새 용어 한 낱말로 읽히는데 청크는 새벽 `retag` 까지 옛 낱말이라, 그때까지 그 용어로 묻는 검색과 답변이 빔.
"""
import logging

from rag_pipeline.index_dictionary import lock_dictionary
from rag_pipeline.jobs.sweep import look_again
from rag_pipeline.pack_database import column_list
from rag_pipeline.pack_ontology import CONCEPT, retag_ontology

log = logging.getLogger(__name__)
OFF_SQL = "SELECT concept_id FROM ontology_concept WHERE source_doc_id = $1 AND status = 'approved' AND NOT is_active"
ON_SQL = f"SELECT {column_list(CONCEPT)} FROM ontology_concept WHERE concept_id = ANY($1::text[]) AND status = 'approved' AND is_active"


async def terms_off(conn, doc_id: str) -> list[str]:
    """작업을 시작할 때 꺼져 있던 승인 용어. 대부분의 문서는 빈 목록."""
    return [row["concept_id"] for row in await conn.fetch(OFF_SQL, doc_id)]


async def _mark(conn, off: list[str]) -> None:
    async with conn.transaction():
        await lock_dictionary(conn)
        if on := [dict(row) for row in await conn.fetch(ON_SQL, off)]:
            await retag_ontology(conn, on)
            await look_again(conn)


async def mark_terms(conn, off: list[str]) -> None:
    """`off` 가운데 이 작업이 켠 용어가 든 청크만 다시 표시. 문서는 이미 게시됐으므로 실패해도 알리기만 하고 새벽 `retag` 에 맡김."""
    if not off:
        return
    try:
        await _mark(conn, off)
    except Exception as e:  # noqa: BLE001
        log.warning("다시 켜진 용어를 바로 표시하지 못함. 다음 retag 가 맞춤",
                    extra={"event": "worker.terms_not_marked", "code": getattr(e, "sqlstate", None) or type(e).__name__})
