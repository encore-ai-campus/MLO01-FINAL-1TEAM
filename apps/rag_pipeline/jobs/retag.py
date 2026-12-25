"""사전이나 문서 열람 값이 바뀐 청크를 다시 표시(경계 계약 2.6 · 4.13, 계정 `rag_pipeline`).

사전에서 색인에 쓰는 열과 토큰화 규칙의 지문이 지난번과 다르면 지금 판 · 지난 판 · 켜진 법령을 처음부터 훑고, 같으면 그 뒤로 고쳐진
문서만 봅니다. 결과를 다시 계산해 다른 청크만 씁니다. 본문과 임베딩은 건드리지 않습니다.
`pipeline_checkpoint('retag')`: `done`(끝까지 마친 훑기) · `sweep`(하는 중인 훑기와 자리).
"""
import json
import logging
import time
from datetime import datetime, timedelta
from uuid import UUID

import asyncpg

from rag_pipeline.chunk_history import _retag_payload, _row_count
from rag_pipeline.index_dictionary import IndexDictionary, dictionary_fingerprint, index_concepts, lock_dictionary
from rag_pipeline.pack_ontology import DOC_BATCH, DOC_DIFF, LAW_UPDATE
from rag_shared.tokenize import tsv_source
from rag_shared.version_header import split_header

log = logging.getLogger(__name__)

BUDGET_S = 3600.0  # 넘으면 자리를 적고 끝냄. 다음 실행이 이어서 함
PAGE = 200
# updated_at 은 고친 트랜잭션이 시작한 시각이라, 훑기 앞에 시작해 뒤에 커밋된 변경은 하루 겹쳐 봐야 잡힘
OVERLAP = timedelta(days=1)

# 검수 대기 판은 머리말의 열람 값으로 표시돼 있고 승인할 때 다시 계산하므로 보지 않음. 반려 판은 지워질 것
VERSIONS_SQL = """
SELECT v.version_id AS id, v.doc_id FROM document_version v JOIN document d ON d.doc_id = v.doc_id
WHERE v.version_id > $1 AND v.version_status IN ('active', 'archived') AND ($2::timestamptz IS NULL OR d.updated_at >= $2)
  AND (EXISTS (SELECT FROM chunk c WHERE c.version_id = v.version_id)
       OR EXISTS (SELECT FROM chunk_history c WHERE c.version_id = v.version_id))
ORDER BY v.version_id LIMIT $3
"""
LAWS_SQL = """
SELECT law_version_id AS id FROM law_reference
WHERE law_version_id > $1 AND status = 'active' AND $2::timestamptz IS NULL ORDER BY law_version_id LIMIT $3
"""
DOCUMENT_SQL = "SELECT title, knowledge_pack, allowed_depts, security_level FROM document WHERE doc_id = $1 FOR UPDATE"
RAW_SQL = "SELECT raw_markdown FROM document_version WHERE version_id = $1 AND version_status IN ('active', 'archived')"
RETAG_SQL = {table: f"UPDATE {table} c SET tsv = to_tsvector('simple', a.source), concept_ids = a.concepts, applied_dict_version = $2"
                    f" FROM {DOC_BATCH} WHERE {DOC_DIFF}" for table in ("chunk", "chunk_history")}
SAVE_SQL = """
INSERT INTO pipeline_checkpoint (pipeline_name, metadata_json) VALUES ('retag', $1::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = EXCLUDED.metadata_json, last_processed_at = now()
"""


class DictionaryChanged(Exception):
    """훑는 사이 사전이 바뀜: 새 사전으로 처음부터."""


async def _lock_same_dictionary(conn, fingerprint: str) -> None:
    """잠근 뒤에 봄: 잠그기 전에 보면 그 틈에 새 용어로 게시된 청크를 옛 용어로 되돌려 쓸 수 있음."""
    await lock_dictionary(conn)
    if dictionary_fingerprint(await index_concepts(conn)) != fingerprint:
        raise DictionaryChanged


def _header(raw: str) -> dict:
    """머리말을 읽을 수 없으면 `{}`(문서 제목을 씀). `split_header` 는 깨진 날짜 · 너무 깊은 글에서 예외를 냄. 거기서 `{}` 로 바꾸면
    지금은 오류로 끝나는 검수 변경점 화면이 못 읽은 판의 본문을 ADMIN 에게 열어 주므로 여기서만 바꿈."""
    try:
        return split_header(raw)[0]
    except (ValueError, RecursionError):
        return {}


async def _retag_version(conn, dictionary, fingerprint: str, row) -> int:
    async with conn.transaction():
        await _lock_same_dictionary(conn, fingerprint)
        document = await conn.fetchrow(DOCUMENT_SQL, row["doc_id"])
        raw = await conn.fetchval(RAW_SQL, row["id"])
        if raw is None:  # 그 사이 지워졌거나 상태가 바뀜
            return 0
        head = _header(raw)
        written = 0
        for table, update in RETAG_SQL.items():
            chunks = await conn.fetch(f"SELECT chunk_id, section_path, content FROM {table} WHERE version_id = $1", row["id"])
            payload = _retag_payload(chunks, dictionary, head, document)
            written += _row_count(await conn.execute(update, payload, dictionary.version))
        return written


async def _retag_law(conn, dictionary, fingerprint: str, row) -> int:
    async with conn.transaction():
        await _lock_same_dictionary(conn, fingerprint)
        title = await conn.fetchval("SELECT title FROM law_reference WHERE law_version_id = $1", row["id"])
        chunks = await conn.fetch("SELECT law_chunk_id, section_path, content FROM law_chunk WHERE law_version_id = $1", row["id"])
        payload = json.dumps([{"id": c["law_chunk_id"], "source": tsv_source(title, c["section_path"], c["content"])} for c in chunks])
        return len(await conn.fetch(LAW_UPDATE, payload))


STAGES = {"documents": (VERSIONS_SQL, _retag_version, "laws"), "laws": (LAWS_SQL, _retag_law, None)}


def next_sweep(state: dict, fingerprint: str, now: datetime) -> dict:
    """하던 훑기의 지문이 지금과 같으면 이어서, 아니면 새로. 처음부터 다 볼 까닭: 마친 적이 없음 · 사전이 바뀜 ·
    다른 사전으로 다 훑다 만 것이 있음(사전이 도로 돌아왔어도 일부 청크는 그 사전으로 쓰였음)."""
    sweep, done = state.get("sweep"), state.get("done")
    if sweep and sweep["fingerprint"] == fingerprint:
        return sweep
    same = bool(done and done["fingerprint"] == fingerprint)
    full = not same or bool(sweep and sweep["full"])
    since = None if full else (datetime.fromisoformat(done["started_at"]) - OVERLAP).isoformat()
    return {"fingerprint": fingerprint, "started_at": now.isoformat(), "full": full, "since": since,
            "stage": "documents", "after": None, "redo": False}


async def _save(conn, state: dict) -> None:
    await conn.execute(SAVE_SQL, json.dumps(state))


async def _remaining(conn, state: dict, deadline: float):
    """`state["sweep"]` 의 자리부터 (훑기, 고치는 함수, 판) 하나씩. 시간이 다 되면 멈추고, 끝까지 가면 `stage` 가 None."""
    sweep = state["sweep"]
    since = sweep["since"] and datetime.fromisoformat(sweep["since"])
    while sweep["stage"]:
        page_sql, retag_one, following = STAGES[sweep["stage"]]
        rows = await conn.fetch(page_sql, UUID(sweep["after"] or "0" * 32), since, PAGE)
        for row in rows:
            if time.monotonic() >= deadline:
                return
            yield sweep, retag_one, row
            sweep["after"] = str(row["id"])
        if len(rows) < PAGE:
            sweep["stage"], sweep["after"] = following, None
        await _save(conn, state)


def _skip_version(conn, tally, sweep: dict, error: Exception) -> None:
    """DB 오류는 다시 하면 될 수 있어 이 훑기를 마친 것으로 치지 않음."""
    if conn.is_closed():
        raise error
    tally.fail(error)
    sweep["redo"] = True


async def _walk(conn, tally, dictionary, remaining) -> None:
    async for sweep, retag_one, row in remaining:
        try:
            tally.done += await retag_one(conn, dictionary, sweep["fingerprint"], row)
        except asyncpg.PostgresError as e:
            _skip_version(conn, tally, sweep, e)


async def retag(conn, tally) -> None:
    """`done` 은 고쳐 쓴 청크 수."""
    deadline = time.monotonic() + BUDGET_S
    state = json.loads(await conn.fetchval("SELECT metadata_json::text FROM pipeline_checkpoint WHERE pipeline_name = 'retag'") or "{}")
    while True:
        dictionary = await IndexDictionary.load(conn)
        fingerprint = dictionary_fingerprint([row for row, _ in dictionary.patterns])
        state["sweep"] = next_sweep(state, fingerprint, await conn.fetchval("SELECT clock_timestamp()"))
        await _save(conn, state)  # 쓰기 전에 적음: 도중에 죽어도 이 사전으로 일부를 썼다는 것이 남음
        try:
            await _walk(conn, tally, dictionary, _remaining(conn, state, deadline))
        except DictionaryChanged:
            continue
        break
    sweep = state["sweep"]
    if sweep["stage"]:
        log.info("시간이 다 되어 다음 실행이 이어서 함", extra={"event": "job.partial"})
    elif sweep["redo"]:
        sweep |= {"stage": "documents", "after": None, "redo": False}
    else:
        state = {"done": {"fingerprint": sweep["fingerprint"], "started_at": sweep["started_at"]}}
    await _save(conn, state)
