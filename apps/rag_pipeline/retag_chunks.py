"""청크의 색인 열을 지금 사전으로 다시 쓰기. 밤 재표시(`jobs/retag`)와 워커의 사전 따라가기(`dictionary_watch`)가 판 하나를 같은 함수로
고치고, 바뀐 표기가 든 청크 찾기는 팩 설치(`pack_ontology`)와 사전 따라가기가 같이 씀. `retag` 밖에서 색인 열을 쓴 쪽은
`look_again` 으로 다음 `retag` 에 알림."""
import json
from itertools import batched

from rag_pipeline.chunk_history import retag_payload, row_count
from rag_pipeline.index_dictionary import dictionary_fingerprint, index_concepts, lock_dictionary, version_index_inputs
from rag_pipeline.retag_sql import LAW_UPDATE, doc_update
from rag_shared.tokenize import dictionary_match_key, tsv_source
from rag_shared.version_header import header_or_empty

SCAN_PREFETCH = 256
VERSION_PREFETCH = 64
SLICE = 50  # 토큰화는 이벤트 루프를 막으므로 이만큼마다 DB 에 쓰며 다른 작업에 차례를 넘김

VERSION_SCAN = """
SELECT v.version_id, v.raw_markdown, d.title, d.knowledge_pack, d.allowed_depts, d.security_level
FROM document_version v JOIN document d ON d.doc_id=v.doc_id
WHERE EXISTS (SELECT 1 FROM chunk c WHERE c.version_id=v.version_id)
"""
DOC_SCAN = "SELECT chunk_id, version_id, section_path, content FROM chunk ORDER BY chunk_id"
LAW_SCAN = """
SELECT c.law_chunk_id, c.law_version_id, c.section_path, c.content, v.title
FROM law_chunk c JOIN law_reference v ON v.law_version_id=c.law_version_id
ORDER BY c.law_chunk_id
"""
DOCUMENT_SQL = "SELECT title, knowledge_pack, allowed_depts, security_level FROM document WHERE doc_id = $1 FOR UPDATE"
RAW_SQL = "SELECT raw_markdown FROM document_version WHERE version_id = $1 AND version_status IN ('active', 'archived')"

LOOK_AGAIN_SQL = """
UPDATE pipeline_checkpoint SET metadata_json = jsonb_set(metadata_json, '{fingerprint}', '""')
WHERE pipeline_name = 'retag' AND metadata_json->>'fingerprint' <> $1
"""


class DictionaryChanged(Exception):
    """고치는 사이 사전이 바뀜: 부르는 쪽이 새 사전으로 다시 시작."""


async def changed_chunks(conn, changed, *, law, prefetch=SCAN_PREFETCH):
    """바뀐 표기(`dictionary_match_key` 의 값)가 제목 · 절 이름 · 본문에 든 청크와 그 제목 · 열람 값(법령은 None). 트랜잭션 안에서."""
    versions = {}
    if not law:
        async for version in conn.cursor(VERSION_SCAN, prefetch=VERSION_PREFETCH):
            head = header_or_empty(version["raw_markdown"])  # 못 읽으면 문서 제목(판을 다시 쓸 때와 같음). 열람 값은 문서에서 읽음
            versions[version["version_id"]] = version_index_inputs(head, version, pending=False)
    async for row in conn.cursor(LAW_SCAN if law else DOC_SCAN, prefetch=prefetch):
        title, acl = (row["title"], None) if law else versions[row["version_id"]]
        text = dictionary_match_key("\n".join((title, row["section_path"], row["content"])))
        if any(term in text for term in changed):
            yield row, title, acl


async def _retag_version(conn, dictionary, row) -> int:
    document = await conn.fetchrow(DOCUMENT_SQL, row["doc_id"])
    raw = await conn.fetchval(RAW_SQL, row["id"])
    if raw is None:  # 그 사이 지워졌거나 상태가 바뀜
        return 0
    head, written = header_or_empty(raw), 0  # 못 읽으면 문서 제목을 씀
    for table in ("chunk", "chunk_history"):
        chunks = await conn.fetch(f"SELECT chunk_id, section_path, content FROM {table} WHERE version_id = $1", row["id"])
        for part in batched(chunks, SLICE):
            dictionary.install()
            payload = retag_payload(part, dictionary, head, document)
            written += row_count(await conn.execute(doc_update(table), payload, dictionary.version))
    return written


async def _retag_law(conn, dictionary, row) -> int:
    title, written = await conn.fetchval("SELECT title FROM law_reference WHERE law_version_id = $1", row["id"]), 0
    chunks = await conn.fetch("SELECT law_chunk_id, section_path, content FROM law_chunk WHERE law_version_id = $1", row["id"])
    for part in batched(chunks, SLICE):
        dictionary.install()
        payload = json.dumps([{"id": c["law_chunk_id"], "source": tsv_source(title, c["section_path"], c["content"])} for c in part])
        written += row_count(await conn.execute(LAW_UPDATE, payload))
    return written


RETAG = {"documents": _retag_version, "laws": _retag_law}


async def retag_one(conn, dictionary, stage: str, row) -> int:
    """판 하나(`id`, 문서는 `doc_id` 도)를 한 트랜잭션에서. 고쳐 쓴 청크 수. 지문은 사전을 잠근 뒤에 봄: 잠그기 전에 보면 그 틈에
    새 용어로 게시된 청크를 옛 용어로 되돌려 쓸 수 있음."""
    async with conn.transaction():
        await lock_dictionary(conn)
        if dictionary_fingerprint(await index_concepts(conn)) != dictionary.fingerprint:
            raise DictionaryChanged
        return await RETAG[stage](conn, dictionary, row)


async def look_again(conn, fingerprint: str = "") -> None:
    """`retag` 밖에서 색인 열(`tsv` · `concept_ids`)을 쓴 트랜잭션이 끝에 부름(팩 설치 · 법령 적재). 그 뒤 사전이 적힌 것으로 되돌아오면
    지문만으로는 그 청크가 다른 사전으로 쓰인 것을 알 수 없어, 다음 `retag` 가 모두 다시 보게 함. 새로 쓴 청크뿐이면 쓴 사전의 지문을
    줌: 적힌 것과 같으면 훑은 사전으로 쓴 것이라 표시를 남기지 않음. 옛 사전의 청크가 남았을 수 있으면 비움."""
    await conn.execute(LOOK_AGAIN_SQL, fingerprint)
