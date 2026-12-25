"""색인 열을 다시 계산한 값과 다른 청크만 고치는 SQL. 팩 설치(`pack_ontology`) · 밤 재표시(`jobs/retag`) · 워커의 사전 따라가기(`dictionary_watch`)가 같이 씀.

`$1` 은 다시 계산한 값의 JSON 배열(문서 청크 `id` · `source` · `concepts`, 법령 청크 `id` · `source`), 문서 쪽 `$2` 는 적어 둘 사전 판.
"""
DOC_BATCH = "jsonb_to_recordset($1::jsonb) AS a(id varchar, source text, concepts text[])"
DOC_DIFF = """
c.chunk_id=a.id AND (c.tsv IS DISTINCT FROM to_tsvector('simple', a.source) OR c.concept_ids IS DISTINCT FROM a.concepts)
"""
DOC_HAS_DIFF = f"SELECT EXISTS (SELECT FROM chunk c, {DOC_BATCH} WHERE {DOC_DIFF})"
LAW_BATCH = "jsonb_to_recordset($1::jsonb) AS a(id varchar, source text)"
LAW_DIFF = "c.law_chunk_id=a.id AND c.tsv IS DISTINCT FROM to_tsvector('simple', a.source)"
LAW_HAS_DIFF = f"SELECT EXISTS (SELECT FROM law_chunk c, {LAW_BATCH} WHERE {LAW_DIFF})"
LAW_UPDATE = f"UPDATE law_chunk c SET tsv=to_tsvector('simple', a.source) FROM {LAW_BATCH} WHERE {LAW_DIFF}"


def doc_update(table: str) -> str:
    """`table` 은 코드에 적힌 표 이름(`chunk` · `chunk_history`)만."""
    return (f"UPDATE {table} c SET tsv=to_tsvector('simple', a.source), concept_ids=a.concepts, applied_dict_version=$2"
            f" FROM {DOC_BATCH} WHERE {DOC_DIFF}")
