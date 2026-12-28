"""v2.4 chunk / chunk_history 이동 도우미와 보존·정리 공통 SQL 조건.

잠금 규약:
- 호출자는 반드시 `lock_dictionary(conn, shared=True)` → `document FOR UPDATE`
  (필요 시 `document_version FOR UPDATE`) 순서로 잠근 트랜잭션 안에서 이동·재태깅 함수를 부른다.
- 퇴사자 가림 호출자도 같은 트랜잭션에서 `document FOR UPDATE` 를 먼저 잡은 뒤
  `fn_redact_offboarded_version` → `fn_redact_offboarded_chunk` 를 불러야 한다
  (가림 함수는 문서 행을 잠그지 않아 `promote_version_chunks` 와 겹치면 가리지 않은 청크가 `chunk` 에 남을 수 있다).
"""
import asyncio
import json
import logging
from collections.abc import Mapping

from rag_pipeline.index_dictionary import IndexDictionary, lock_dictionary, version_index_inputs
from rag_pipeline.reconcile import RECONCILE_PERIOD_S
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock, connection_lost
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.policy_settings.retention_policy import RetentionPolicy
from rag_shared.tokenize import tsv_source

log = logging.getLogger(__name__)
DEMOTE_RECONCILE_KEY = "chunk-history-demote"

RETENTION_SQL = "SELECT setting_value::text FROM system_setting WHERE setting_key = 'retention_policy'"


async def read_retention(conn) -> RetentionPolicy:
    """보존 판 수 · 연수(`system_setting('retention_policy')`, DB 정리 함수와 같은 값). 한 바퀴 · 작업마다 불러 재시작 없이 반영.
    행이 없으면 기본값, 틀린 값은 `ValueError`(pydantic) — DB 정리 함수도 그날 멈추는 값이라 부르는 쪽이 그 바퀴를 건너뜀."""
    raw = await conn.fetchval(RETENTION_SQL)
    return DEFAULTS["retention_policy"] if raw is None else parse_setting("retention_policy", raw)


def retention_args(policy: RetentionPolicy) -> tuple[int, int]:
    """아래 두 조건의 SQL 인자 (판 수, 연수) — `$n`, `$n+1` 자리에 이 순서로."""
    return policy.chunk_keep_versions, policy.chunk_keep_years


def _kept_archived_sql(n: int) -> str:
    """fn_purge_doc_chunks(증분 20261223_01) 와 같은 최근 N판 보존 집합. N = `$n`."""
    return f"""
    SELECT prior.version_id
    FROM document_version prior
    WHERE prior.doc_id = d.doc_id
      AND prior.version_status = 'archived'
      AND prior.version_id IS DISTINCT FROM d.current_version_id
    ORDER BY fn_parse_doc_version_key(prior.doc_version) DESC, prior.created_at DESC
    LIMIT ${n}
"""


def retained_archived_predicate(n: int) -> str:
    """보존 범위(F 소급 대상): 현행을 뺀 최근 N판 또는 M년 이내 archived 판. N = `$n`, M = `$n+1`(retention_args)."""
    return f"""
    v.version_status = 'archived'
    AND v.version_id IS DISTINCT FROM d.current_version_id
    AND (
        v.created_at >= NOW() - make_interval(years => ${n + 1})
        OR v.version_id IN ({_kept_archived_sql(n)})
    )
"""


def purgeable_archived_predicate(n: int) -> str:
    """정리 범위(D 보관 고정 대상, fn_purge_doc_chunks 삭제 조건의 보관 고정 셋 제외 부분):
    현행을 뺀 최근 N판 밖이면서 M년을 넘긴 archived 판. N = `$n`, M = `$n+1`(retention_args)."""
    return f"""
    v.version_status = 'archived'
    AND v.version_id IS DISTINCT FROM d.current_version_id
    AND v.created_at < NOW() - make_interval(years => ${n + 1})
    AND v.version_id NOT IN ({_kept_archived_sql(n)})
"""

DEMOTE_INSERT_SQL = """
INSERT INTO chunk_history (
    chunk_id, doc_id, version_id, chunk_index, section_path, content,
    tsv, embedding, concept_ids, applied_dict_version
)
SELECT chunk_id, doc_id, version_id, chunk_index, section_path, content,
       tsv, embedding, concept_ids, applied_dict_version
FROM chunk
WHERE doc_id = $1 AND version_id = $2
ON CONFLICT (chunk_id) DO NOTHING
"""

DEMOTE_DELETE_SQL = "DELETE FROM chunk WHERE doc_id = $1 AND version_id = $2"

PROMOTE_INSERT_SQL = """
INSERT INTO chunk (
    chunk_id, doc_id, version_id, chunk_index, section_path, content,
    tsv, embedding, concept_ids, applied_dict_version
)
SELECT ch.chunk_id, ch.doc_id, ch.version_id, ch.chunk_index, ch.section_path, ch.content,
       to_tsvector('simple', a.source), ch.embedding, a.concepts, $2
FROM chunk_history ch
JOIN jsonb_to_recordset($1::jsonb) AS a(id varchar, source text, concepts text[])
  ON a.id = ch.chunk_id
WHERE ch.doc_id = $3 AND ch.version_id = $4
"""

PROMOTE_DELETE_SQL = "DELETE FROM chunk_history WHERE doc_id = $1 AND version_id = $2"

RETAG_CURRENT_SQL = """
UPDATE chunk c
SET tsv = to_tsvector('simple', a.source),
    concept_ids = a.concepts,
    applied_dict_version = $2
FROM jsonb_to_recordset($1::jsonb) AS a(id varchar, source text, concepts text[])
WHERE c.chunk_id = a.id AND c.doc_id = $3 AND c.version_id = $4
"""


def _row_count(status: str) -> int:
    return int(status.rsplit(" ", 1)[-1])


def _retag_payload(rows, dictionary: IndexDictionary, head: Mapping, document: Mapping) -> str:
    title, acl = version_index_inputs(head, document, pending=False)
    items = []
    for row in rows:
        source = tsv_source(title, row["section_path"], row["content"])
        items.append({"id": row["chunk_id"], "source": source, "concepts": dictionary.concepts(source, *acl)})
    return json.dumps(items)


async def demote_version_chunks(conn, doc_id: str, version_id) -> int:
    """판 하나의 청크를 `chunk` → `chunk_history` 로 내린다. 색인 세 열은 그대로 둔다."""
    await conn.execute(DEMOTE_INSERT_SQL, doc_id, version_id)
    return _row_count(await conn.execute(DEMOTE_DELETE_SQL, doc_id, version_id))


async def promote_version_chunks(conn, doc_id: str, version_id, head: Mapping, document: Mapping) -> int:
    """판 하나의 청크를 `chunk_history` → `chunk` 로 올린다.

    `content`·`embedding` 은 그대로 옮기고, `tsv`·`concept_ids`·`applied_dict_version` 은
    지금 사전과 지금 문서 열람 값으로 항상 다시 계산한다(A급 문서는 빈 개념 배열).
    """
    rows = await conn.fetch(
        "SELECT chunk_id, section_path, content FROM chunk_history "
        "WHERE doc_id = $1 AND version_id = $2 ORDER BY chunk_index, chunk_id",
        doc_id, version_id,
    )
    if not rows:
        return 0
    dictionary = await IndexDictionary.load(conn)
    payload = _retag_payload(rows, dictionary, head, document)
    await conn.execute(PROMOTE_INSERT_SQL, payload, dictionary.version, doc_id, version_id)
    return _row_count(await conn.execute(PROMOTE_DELETE_SQL, doc_id, version_id))


async def retag_current_version_chunks(conn, doc_id: str, version_id, head: Mapping, document: Mapping) -> int:
    """`chunk` 에 아직 남은 판 청크의 색인 세 열만 지금 사전·지금 문서 열람 값으로 다시 쓴다."""
    rows = await conn.fetch(
        "SELECT chunk_id, section_path, content FROM chunk "
        "WHERE doc_id = $1 AND version_id = $2 ORDER BY chunk_index, chunk_id",
        doc_id, version_id,
    )
    if not rows:
        return 0
    dictionary = await IndexDictionary.load(conn)
    payload = _retag_payload(rows, dictionary, head, document)
    return _row_count(await conn.execute(RETAG_CURRENT_SQL, payload, dictionary.version, doc_id, version_id))


NONCURRENT_DOCS_SQL = """
SELECT DISTINCT c.doc_id
FROM chunk c
JOIN document d ON d.doc_id = c.doc_id
JOIN document_version v ON v.version_id = c.version_id AND v.doc_id = c.doc_id
WHERE d.current_version_id IS DISTINCT FROM c.version_id
  AND v.version_status IN ('archived', 'pending_review')
ORDER BY c.doc_id
"""

NONCURRENT_VERSIONS_SQL = """
SELECT c.version_id, count(*)::int AS chunk_count
FROM chunk c
JOIN document_version v ON v.version_id = c.version_id AND v.doc_id = c.doc_id
WHERE c.doc_id = $1
  AND v.version_id IS DISTINCT FROM $2::uuid
  AND v.version_status IN ('archived', 'pending_review')
GROUP BY c.version_id
ORDER BY c.version_id
"""


async def demote_noncurrent_document_chunks(conn, doc_id: str, *, dry_run: bool = False) -> tuple[int, int]:
    """문서 하나의 `chunk` 에 남은 `archived`·`pending_review` 판을 `chunk_history` 로 내린다.

    반환: `(옮긴 판 수, 옮긴 청크 수)`. `rejected` 판은 건드리지 않는다(03:00 정리 함수가 `chunk` 에서도 삭제).
    """
    if dry_run:
        curr = await conn.fetchrow("SELECT current_version_id FROM document WHERE doc_id = $1", doc_id)
        if curr is None:
            return 0, 0
        rows = await conn.fetch(NONCURRENT_VERSIONS_SQL, doc_id, curr["current_version_id"])
        return len(rows), sum(row["chunk_count"] for row in rows)
    async with conn.transaction():
        await lock_dictionary(conn)
        curr = await conn.fetchrow("SELECT current_version_id FROM document WHERE doc_id = $1 FOR UPDATE", doc_id)
        if curr is None:
            return 0, 0
        rows = await conn.fetch(NONCURRENT_VERSIONS_SQL, doc_id, curr["current_version_id"])
        moved_chunks = 0
        for row in rows:
            moved_chunks += await demote_version_chunks(conn, doc_id, row["version_id"])
        return len(rows), moved_chunks


async def reconcile_noncurrent_chunks(pool) -> int:
    """5분 대조: 워커 밖에서 현행이 내려간 `archived`·`pending_review` 판 청크를 `chunk_history` 로 내린다."""
    moved_versions = 0
    async with pool.acquire() as conn, advisory_lock(conn, RECONCILE_LOCK, DEMOTE_RECONCILE_KEY) as owns_cycle:
        if not owns_cycle:
            return 0
        docs = await conn.fetch(NONCURRENT_DOCS_SQL)
        for doc in docs:
            try:
                versions_moved, _ = await demote_noncurrent_document_chunks(conn, doc["doc_id"])
                moved_versions += versions_moved
            except Exception as exc:
                log.warning("지난 판 청크 내리기 실패",
                            extra={"event": "chunk_history.demote_failed", "code": type(exc).__name__})
                if connection_lost(conn) or conn.is_in_transaction():
                    return moved_versions
    return moved_versions


async def watch_noncurrent_chunks(pool, *, period_s: float | None = None) -> None:
    """내리기 대조(E′) 전용 주기 루프. 예약 대조와 독립된 task 로 돈다."""
    while True:
        await asyncio.sleep(RECONCILE_PERIOD_S if period_s is None else period_s)
        try:
            await reconcile_noncurrent_chunks(pool)
        except Exception as exc:
            log.warning("지난 판 청크 내리기 대조 주기를 완료하지 못했습니다",
                        extra={"event": "chunk_history.demote_reconcile_failed", "code": type(exc).__name__})
