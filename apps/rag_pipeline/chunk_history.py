"""v2.4 chunk / chunk_history 이동 도우미와 보존·정리 공통 SQL 조건.

잠금 규약:
- 호출자는 반드시 `lock_dictionary(conn, shared=True)` → `document FOR UPDATE`
  (필요 시 `document_version FOR UPDATE`) 순서로 잠근 트랜잭션 안에서 이동·재태깅 함수를 부른다.
- 퇴사자 가림 호출자도 같은 트랜잭션에서 `document FOR UPDATE` 를 먼저 잡은 뒤
  `fn_redact_offboarded_version` → `fn_redact_offboarded_chunk` 를 불러야 한다
  (가림 함수는 문서 행을 잠그지 않아 `promote_version_chunks` 와 겹치면 가리지 않은 청크가 `chunk` 에 남을 수 있다).
"""
import json
from collections.abc import Mapping

from rag_pipeline.index_dictionary import IndexDictionary, version_index_inputs
from rag_shared.tokenize import tsv_source

# fn_purge_doc_chunks(init_v2.4.sql:761-788) 와 동일한 최근 5판 보존 집합.
TOP5_ARCHIVED_SQL = """
    SELECT prior.version_id
    FROM document_version prior
    WHERE prior.doc_id = d.doc_id
      AND prior.version_status = 'archived'
      AND prior.version_id IS DISTINCT FROM d.current_version_id
    ORDER BY fn_parse_doc_version_key(prior.doc_version) DESC, prior.created_at DESC
    LIMIT 5
"""

# 보존 범위(F 소급 대상): 현행을 뺀 최근 5판 또는 3년 이내 archived 판.
RETAINED_ARCHIVED_PREDICATE = f"""
    v.version_status = 'archived'
    AND v.version_id IS DISTINCT FROM d.current_version_id
    AND (
        v.created_at >= NOW() - INTERVAL '3 years'
        OR v.version_id IN ({TOP5_ARCHIVED_SQL})
    )
"""

# 정리 범위(D 보관 고정 대상, fn_purge_doc_chunks 삭제 조건의 보관 고정 셋 제외 부분):
# 현행을 뺀 최근 5판 밖이면서 3년을 넘긴 archived 판.
PURGEABLE_ARCHIVED_PREDICATE = f"""
    v.version_status = 'archived'
    AND v.version_id IS DISTINCT FROM d.current_version_id
    AND v.created_at < NOW() - INTERVAL '3 years'
    AND v.version_id NOT IN ({TOP5_ARCHIVED_SQL})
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
