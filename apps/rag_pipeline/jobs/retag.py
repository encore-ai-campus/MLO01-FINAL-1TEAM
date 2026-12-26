"""사전이나 문서 열람 값이 바뀐 청크를 다시 표시(경계 계약 2.6 · 4.13, 계정 `rag_pipeline`).

사전에서 색인에 쓰는 열과 토큰화 규칙의 지문이 지난번과 다르면 지금 판 · 지난 판 · 켜진 법령을 모두 훑고, 같으면 그 뒤로 고쳐진
문서만 봅니다. 결과를 다시 계산해 다른 청크만 씁니다. 본문과 임베딩은 건드리지 않습니다. 어디까지 봤는지는 `sweep.py`.
"""
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from rag_pipeline.index_dictionary import IndexDictionary
from rag_pipeline.jobs import skip_failed
from rag_pipeline.jobs.sweep import LOCK_SQL, Sweep, save, start
from rag_pipeline.lineage import retagging
from rag_pipeline.retag_chunks import DictionaryChanged, retag_one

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
STAGES = {"documents": VERSIONS_SQL, "laws": LAWS_SQL}


@dataclass
class Walk:
    """실행 하나가 들고 다니는 것."""
    dictionary: IndexDictionary
    sweep: Sweep
    deadline: float
    count: Callable | None = None  # `lineage.retagging` 이 준 셈


async def _retag_page(conn, tally, walk: Walk, rows) -> bool:
    """판 하나씩 고치고 자리를 옮김. 시간이 다 되면 False. DB 오류가 난 판은 세고 넘어가되 이 훑기를 마친 것으로 치지 않음."""
    for row in rows:
        if time.monotonic() >= walk.deadline:
            return False
        failed = tally.failed
        with skip_failed(conn, tally):
            walk.count(row, await retag_one(conn, walk.dictionary, walk.sweep.stage, row))
        walk.sweep.redo |= tally.failed > failed
        walk.sweep.after = str(row["id"])
    return True


async def _walk(conn, tally, walk: Walk) -> bool:
    """쪽을 넘기며 끝까지 봤으면 True, 시간이 다 됐으면 False."""
    while True:
        rows = await conn.fetch(STAGES[walk.sweep.stage], *walk.sweep.window(), PAGE)
        if not await _retag_page(conn, tally, walk, rows):
            return False
        if len(rows) < PAGE and not walk.sweep.next_stage():
            return True
        await save(conn, walk.sweep)


async def _begin(conn, deadline: float) -> Walk:
    """지금 사전을 올리고 볼 것을 정함. 확인 기록을 잠근 채 사전을 읽어, 그 사이 끝난 설치의 표시를 놓치지 않음."""
    async with conn.transaction():
        await conn.execute(LOCK_SQL)
        dictionary = await IndexDictionary.load(conn)
        return Walk(dictionary, await start(conn, dictionary.fingerprint), deadline)


async def _one_dictionary(conn, tally, walk: Walk) -> bool:
    """사전 하나로 훑고 자리를 적음. 도중에 사전이 바뀌면 False."""
    try:
        finished = await _walk(conn, tally, walk)
    except DictionaryChanged:
        await save(conn, walk.sweep)
        return False
    if not finished:
        log.info("시간이 다 되어 다음 실행이 이어서 함", extra={"event": "job.partial"})
    await save(conn, walk.sweep.close() if finished else walk.sweep)
    return True


async def retag(conn, tally) -> None:
    """`done` 은 고쳐 쓴 청크 수."""
    deadline, ended = time.monotonic() + BUDGET_S, False
    while not ended:
        walk = await _begin(conn, deadline)
        async with retagging(conn, "nightly", walk.dictionary.fingerprint, tally) as walk.count:
            ended = await _one_dictionary(conn, tally, walk)
