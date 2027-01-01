"""문서의 머리말에 용어로 적혔는데 사전에 없는 말(06 데이터 명세 43 · 71줄). 읽기만 하고 할 일로 올리지 않음: 더하는 것은 `POST /ontology/concepts`.

판의 머리말에 용어 목록을 남긴 뒤로 올린 판에만 있음. 머리말 없이 올린 Word · PDF 에도 없음.
"""
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping

import yaml

from rag_api.contracts.unregistered_terms import UnregisteredTerm, UnregisteredTermsResponse
from rag_api.knowledge_engine.acl import not_reference
from rag_shared.concept_access import concept_view_sql
from rag_shared.current_version import current_predicate, today_kst
from rag_shared.policy.document_view import Reader, view_sql
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.sql import Sql, render
from rag_shared.term_overlap import term_key
from rag_shared.version_header import HEAD_CHARS

DOCS_SHOWN = 5
# 머리말의 용어 한 줄만 떼어 읽음. 외부 참고 사례는 우리 회사의 말이 아님(원문 "비벤치마크 문서")
HEADER_TERMS_SQL = r"""
SELECT d.doc_id, h.terms FROM document d JOIN document_version v ON v.version_id = d.current_version_id
CROSS JOIN LATERAL (SELECT substring(split_part(left(v.raw_markdown, {head}), E'\n---\n', 1) FROM E'\nglossary_terms: ([^\n]+)') AS terms) h
WHERE {current} AND {derivable} AND {seen} AND {own} AND d.knowledge_pack <> 'benchmark' AND h.terms <> 'null'
ORDER BY d.doc_id
"""
KNOWN_SQL = """
SELECT c.canonical_term, c.synonyms FROM ontology_concept c
LEFT JOIN document s ON s.doc_id = c.source_doc_id
WHERE NOT EXISTS (SELECT 1 FROM document d WHERE d.doc_id = c.source_doc_id AND NOT {where})
  AND {concept_visible}
"""  # 회수한 것도: 쓰지 않기로 한 말을 다시 권하지 않음


def _terms(line: str) -> list[str]:
    try:
        terms = yaml.safe_load(line)
    except yaml.YAMLError:
        return []
    return [term for term in terms if isinstance(term, str)] if isinstance(terms, list) else []


def missing(rows: Iterable[Mapping], known: set[str], limit: int) -> list[UnregisteredTerm]:
    """사전에 없는 말을 문서가 많은 순으로. 빈칸 · 대소문자만 다른 것은 같은 말이고, 가장 많이 쓴 표기로 보임."""
    docs, written = defaultdict(list), defaultdict(Counter)
    for row in rows:
        spelled = defaultdict(set)
        for term in _terms(row["terms"]):
            spelled[term_key(term)].add(term)
        for key in spelled.keys() - known - {""}:
            docs[key].append(row["doc_id"])
            written[key].update(spelled[key])
    order = sorted(docs, key=lambda key: (-len(docs[key]), key))[:limit]
    return [UnregisteredTerm(term=min(written[key], key=lambda term: (-written[key][term], term)), documents=len(docs[key]), doc_ids=docs[key][:DOCS_SHOWN]) for key in order]


async def list_terms(pool, who: Reader, limit: int, trace_id: str) -> UnregisteredTermsResponse:
    """요청자가 열 수 있는 현행 문서의 말과 수만."""
    seen = view_sql(who.view)
    sql, args = render(HEADER_TERMS_SQL, head=HEAD_CHARS, current=current_predicate(today_kst()), derivable=derivable_sql(), seen=seen, own=Sql(not_reference()))
    known_sql, known_args = render(KNOWN_SQL, where=seen, concept_visible=concept_view_sql(who.view, "c.security_level", "c.allowed_depts", "s.doc_type"))
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
        known = {term_key(term) for row in await conn.fetch(known_sql, *known_args) for term in (row["canonical_term"], *row["synonyms"])}
    return UnregisteredTermsResponse(terms=missing(rows, known, limit), trace_id=trace_id)
