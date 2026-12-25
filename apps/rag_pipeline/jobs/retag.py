"""사전이나 문서 열람 값이 바뀐 청크를 다시 표시(경계 계약 2.6 · 4.13, 계정 `rag_pipeline`).

사전에서 색인에 쓰는 열과 토큰화 규칙의 지문이 지난번과 다르면 지금 판 · 지난 판 · 켜진 법령을 모두 훑고, 같으면 그 뒤로 고쳐진
문서만 봅니다. 결과를 다시 계산해 다른 청크만 씁니다. 본문과 임베딩은 건드리지 않습니다. 어디까지 봤는지는 `sweep.py`.
"""
import json
import logging
import time
from dataclasses import dataclass

from rag_pipeline.chunk_history import retag_payload, row_count
from rag_pipeline.index_dictionary import IndexDictionary, dictionary_fingerprint, index_concepts, lock_dictionary
from rag_pipeline.jobs import skip_failed
from rag_pipeline.jobs.sweep import Sweep, load, next_sweep, save
from rag_pipeline.retag_sql import LAW_UPDATE, doc_update
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import split_header

log = logging.getLogger(__name__)

BUDGET_S = 3600.0  # 넘으면 자리를 적고 끝냄. 다음 실행이 이어서 함
PAGE = 200

# 검수 대기 판은 머리말의 열람 값으로 표시돼 있고 승인할 때 다시 계산하므로 보지 않음. 반려 판은 지워질 것
VERSIONS_SQL = """
SELECT v.version_id AS id, v.doc_id FROM document_version v JOIN document d ON d.doc_id = v.doc_id
WHERE v.version_id > $1 AND v.version_status IN ('active', 'archived') AND ($2::timestamptz IS NULL OR d.updated_at >= $2)
  AND ($3::uuid IS NULL OR v.version_id <= $3)
  AND (EXISTS (SELECT FROM chunk c WHERE c.version_id = v.version_id)
       OR EXISTS (SELECT FROM chunk_history c WHERE c.version_id = v.version_id))
ORDER BY v.version_id LIMIT $4
"""
LAWS_SQL = """
SELECT law_version_id AS id FROM law_reference
WHERE law_version_id > $1 AND status = 'active' AND $2::timestamptz IS NULL AND ($3::uuid IS NULL OR law_version_id <= $3)
ORDER BY law_version_id LIMIT $4
"""
DOCUMENT_SQL = "SELECT title, knowledge_pack, allowed_depts, security_level FROM document WHERE doc_id = $1 FOR UPDATE"
RAW_SQL = "SELECT raw_markdown FROM document_version WHERE version_id = $1 AND version_status IN ('active', 'archived')"


class DictionaryChanged(Exception):
    """훑는 사이 사전이 바뀜: 새 사전을 올려 그 자리에서 계속."""


def _header(raw: str) -> dict:
    """머리말을 읽을 수 없으면 `{}`(문서 제목을 씀). `split_header` 는 깨진 날짜 · 너무 깊은 글에서 예외를 냄. 거기서 `{}` 로 바꾸면
    지금은 오류로 끝나는 검수 변경점 화면이 못 읽은 판의 본문을 ADMIN 에게 열어 주므로 여기서만 바꿈."""
    try:
        return split_header(raw)[0]
    except (ValueError, RecursionError):
        return {}


async def _retag_version(conn, dictionary, row) -> int:
    document = await conn.fetchrow(DOCUMENT_SQL, row["doc_id"])
    raw = await conn.fetchval(RAW_SQL, row["id"])
    if raw is None:  # 그 사이 지워졌거나 상태가 바뀜
        return 0
    head, written = _header(raw), 0
    for table in ("chunk", "chunk_history"):
        chunks = await conn.fetch(f"SELECT chunk_id, section_path, content FROM {table} WHERE version_id = $1", row["id"])
        if chunks:
            payload = retag_payload(chunks, dictionary, head, document)
            written += row_count(await conn.execute(doc_update(table), payload, dictionary.version))
    return written


async def _retag_law(conn, dictionary, row) -> int:
    title = await conn.fetchval("SELECT title FROM law_reference WHERE law_version_id = $1", row["id"])
    chunks = await conn.fetch("SELECT law_chunk_id, section_path, content FROM law_chunk WHERE law_version_id = $1", row["id"])
    payload = json.dumps([{"id": c["law_chunk_id"], "source": tsv_source(title, c["section_path"], c["content"])} for c in chunks])
    return row_count(await conn.execute(LAW_UPDATE, payload))


STAGES = {"documents": (VERSIONS_SQL, _retag_version), "laws": (LAWS_SQL, _retag_law)}


@dataclass
class Walk:
    """실행 하나가 들고 다니는 것."""
    dictionary: IndexDictionary
    sweep: Sweep
    deadline: float


async def _retag_one(conn, walk: Walk, row) -> int:
    """판 하나를 한 트랜잭션에서. 지문은 사전을 잠근 뒤에 봄: 잠그기 전에 보면 그 틈에 새 용어로 게시된 청크를 옛 용어로 되돌려 쓸 수 있음."""
    async with conn.transaction():
        await lock_dictionary(conn)
        if dictionary_fingerprint(await index_concepts(conn)) != walk.sweep.fingerprint:
            raise DictionaryChanged
        _, retag_chunks = STAGES[walk.sweep.stage]
        return await retag_chunks(conn, walk.dictionary, row)


async def _retag_page(conn, tally, walk: Walk, rows) -> bool:
    """판 하나씩 고치고 자리를 옮김. 시간이 다 되면 False. DB 오류가 난 판은 세고 넘어가되 이 훑기를 마친 것으로 치지 않음."""
    for row in rows:
        if time.monotonic() >= walk.deadline:
            return False
        failed = tally.failed
        with skip_failed(conn, tally):
            tally.done += await _retag_one(conn, walk, row)
        walk.sweep.redo |= tally.failed > failed
        walk.sweep.after = str(row["id"])
    return True


async def _walk(conn, tally, walk: Walk) -> bool:
    """쪽을 넘기며 끝까지 봤으면 True, 시간이 다 됐으면 False."""
    while True:
        page_sql, _ = STAGES[walk.sweep.stage]
        rows = await conn.fetch(page_sql, *walk.sweep.window(), PAGE)
        if not await _retag_page(conn, tally, walk, rows):
            return False
        if len(rows) < PAGE and not walk.sweep.next_stage():
            return True
        await save(conn, walk.sweep)


async def retag(conn, tally) -> None:
    """`done` 은 고쳐 쓴 청크 수."""
    deadline = time.monotonic() + BUDGET_S
    sweep = await load(conn)
    while True:
        dictionary = await IndexDictionary.load(conn)
        fingerprint = dictionary_fingerprint([row for row, _ in dictionary.patterns])
        sweep = next_sweep(sweep, fingerprint, await conn.fetchval("SELECT clock_timestamp()"))
        await save(conn, sweep)  # 쓰기 전에 적음: 도중에 죽어도 이 사전으로 일부를 썼다는 것이 남음
        try:
            finished = await _walk(conn, tally, Walk(dictionary, sweep, deadline))
            break
        except DictionaryChanged:
            continue
    if not finished:
        log.info("시간이 다 되어 다음 실행이 이어서 함", extra={"event": "job.partial"})
    await save(conn, sweep.close() if finished else sweep)
