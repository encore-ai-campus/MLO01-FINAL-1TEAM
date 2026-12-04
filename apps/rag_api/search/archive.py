"""Search the text of readable versions independently of chunk retention."""
import json
import re
from datetime import date
from html import escape
from uuid import uuid4

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import Status
from rag_api.contracts.search import ArchiveHit, ArchiveSearchRequest, ArchiveSearchResponse
from rag_api.documents.service import HEAD_CHARS, header_allows, version_level
from rag_api.knowledge_engine.acl import acl_predicate, active_packs, visible_set
from rag_shared.current_version import today_kst
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header

_CANDIDATES = """
SELECT lv.version_id, lv.doc_version, lv.version_status, lv.effective_from, lv.effective_to,
       lv.version_id = v.version_id AS is_current, left(lv.raw_markdown, {head_chars}) AS head,
       d.doc_id, d.title, d.doc_type, d.security_level
FROM document_version lv JOIN document d ON d.doc_id = lv.doc_id
                         JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where}
  AND (to_tsvector('simple', lv.raw_markdown) @@ plainto_tsquery('simple', {query})
       OR lv.raw_markdown %> {query}::text)
"""
# Keep the archived predicate explicit so PostgreSQL can use the two partial indexes.
CANDIDATE_SQL = f"""
{_CANDIDATES} AND lv.version_status = 'archived'
UNION ALL
{_CANDIDATES} AND lv.version_id = v.version_id
"""

RANK_SQL = """
WITH bodies AS MATERIALIZED (
    SELECT lv.version_id, lv.doc_id, lv.doc_version, lv.effective_from,
           substr(lv.raw_markdown, allowed.body_start) AS body
    FROM unnest($1::uuid[], $2::int[]) AS allowed(version_id, body_start)
    JOIN document_version lv USING (version_id)
), terms AS (
    SELECT plainto_tsquery('simple', $3) AS query
)
SELECT version_id, body, to_tsvector('simple', body) @@ terms.query AS exact
FROM bodies CROSS JOIN terms
WHERE body <> '' AND (to_tsvector('simple', body) @@ terms.query OR body %> $3::text)
ORDER BY ts_rank_cd(to_tsvector('simple', body), terms.query) DESC,
         word_similarity($3, body) DESC, effective_from DESC, doc_id, doc_version, version_id
LIMIT $4
"""

HEADLINES_SQL = """
SELECT ts_headline('simple', body, plainto_tsquery('simple', $2), $3)
FROM unnest($1::text[]) WITH ORDINALITY AS input(body, n)
ORDER BY n
"""

TRIGRAM_WORD_CHARS_SQL = """
SELECT string_agg(ch, '')
FROM unnest($1::text[]) AS chars(ch)
WHERE cardinality(show_trgm(ch)) > 0
"""

# Binary-search among whole-word ends, then among whole-word starts.
TRIGRAM_SPANS_SQL = """
WITH RECURSIVE inputs AS MATERIALIZED (
    SELECT n, body, starts, ends
    FROM unnest($1::text[]) WITH ORDINALITY AS input(body, n)
    JOIN jsonb_to_recordset($3::jsonb) AS bounds(n bigint, starts int[], ends int[]) USING (n)
), prefixes AS (
    SELECT n, 1 AS lo, cardinality(ends) AS hi FROM inputs WHERE cardinality(ends) > 0
    UNION ALL
    SELECT n, CASE WHEN fits THEN lo ELSE mid + 1 END, CASE WHEN fits THEN mid ELSE hi END
    FROM prefixes JOIN inputs USING (n)
    CROSS JOIN LATERAL (SELECT (lo + hi) / 2 AS mid) cut
    CROSS JOIN LATERAL (SELECT left(body, ends[mid]) %> $2::text AS fits) matched
    WHERE lo < hi
), suffixes AS (
    SELECT n, hi AS last_word, 1 AS lo, hi
    FROM prefixes WHERE lo = hi
    UNION ALL
    SELECT n, last_word, CASE WHEN fits THEN mid ELSE lo END, CASE WHEN fits THEN hi ELSE mid - 1 END
    FROM suffixes JOIN inputs USING (n)
    CROSS JOIN LATERAL (SELECT (lo + hi + 1) / 2 AS mid) cut
    CROSS JOIN LATERAL (SELECT substr(body, starts[mid], ends[last_word] - starts[mid] + 1) %> $2::text AS fits) matched
    WHERE lo < hi
)
SELECT starts[lo] AS first, ends[last_word] AS last
FROM inputs LEFT JOIN suffixes ON suffixes.n = inputs.n AND lo = hi
ORDER BY inputs.n
"""


def candidate_query(req: ArchiveSearchRequest, ctx: AuthContext, today: date):
    where = acl_predicate(ctx, active_packs(ctx, False), today) + Sql(" AND d.security_level <> 'A'")
    if req.doc_id is not None:
        where += Sql(" AND d.doc_id = $?", (req.doc_id,))
    if req.as_of_date is not None:
        where += Sql(" AND lv.effective_from <= $? AND (lv.effective_to IS NULL OR lv.effective_to >= $?)",
                     (req.as_of_date, req.as_of_date))
    return render(CANDIDATE_SQL, where=where, head_chars=HEAD_CHARS, query=req.query)


def body_start(row, depts: list[str] | None, own: list[str]) -> int | None:
    head = row["head"]
    try:
        meta, tail = split_header(head)
    except (ValueError, RecursionError):
        return None
    if head.startswith(("---\n", "---\r")) and not meta:
        return None  # The opener exists, but there is no readable header within HEAD_CHARS.
    if version_level(meta, row["security_level"]) == "A":
        return None
    if not row["is_current"] and not header_allows(head, depts, own, row["security_level"]):
        return None
    return len(head) - len(tail) + 1  # PostgreSQL substr is 1-based.


async def full_text_snippets(conn, bodies: list[str], query: str) -> list[str]:
    if not bodies:
        return []
    # Pick markers absent from the source, so escaping cannot turn source markup into our tags.
    nonce = uuid4().hex
    while any(nonce in body for body in bodies):
        nonce = uuid4().hex
    start, stop = f"match_{nonce}_start", f"match_{nonce}_stop"
    options = f"StartSel={start}, StopSel={stop}, MaxFragments=1"
    rows = await conn.fetch(HEADLINES_SQL, bodies, query, options)
    return [escape(row[0]).replace(start, "<mark>").replace(stop, "</mark>") for row in rows]


async def trigram_snippets(conn, bodies: list[str], query: str, snippet_chars: int) -> list[str]:
    if not bodies:
        return []
    # pg_trgm classifies words with the server's character rules, which can differ from Python or an ICU collation.
    chars = await conn.fetchval(TRIGRAM_WORD_CHARS_SQL, list(set().union(*bodies)))
    word = re.compile(f"[{re.escape(chars)}]+") if chars else None
    bounds = []
    for n, body in enumerate(bodies, 1):
        starts, ends = [], []
        for match in word.finditer(body) if word else ():
            starts.append(match.start() + 1)
            ends.append(match.end())
        bounds.append({"n": n, "starts": starts, "ends": ends})
    spans = await conn.fetch(TRIGRAM_SPANS_SQL, bodies, query, json.dumps(bounds))
    snippets = []
    for body, span in zip(bodies, spans, strict=True):
        if span["first"] is None:
            snippets.append(escape(body[:snippet_chars]) + ("…" if len(body) > snippet_chars else ""))
            continue
        start, end = span["first"] - 1, span["last"]
        context = max(0, snippet_chars - (end - start))
        left, right = max(0, start - context // 2), min(len(body), end + (context + 1) // 2)
        snippets.append(("…" if left else "") + escape(body[left:start]) + "<mark>" + escape(body[start:end])
                        + "</mark>" + escape(body[end:right]) + ("…" if right < len(body) else ""))
    return snippets


async def search(pool, req: ArchiveSearchRequest, ctx: AuthContext, trace_id: str, snippet_chars: int) -> ArchiveSearchResponse:
    sql, args = candidate_query(req, ctx, today_kst())
    depts = visible_set(ctx)
    own = [code for code in (ctx.dept_code, *ctx.extra_depts) if code]
    results = []
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        allowed = {}
        for row in await conn.fetch(sql, *args):
            if (first := body_start(row, depts, own)) is not None:
                allowed[row["version_id"]] = (row, first)
        if allowed:
            starts = [first for _, first in allowed.values()]
            ranked = await conn.fetch(RANK_SQL, list(allowed), starts, req.query, req.limit)
            exact = iter(await full_text_snippets(conn, [r["body"] for r in ranked if r["exact"]], req.query))
            fuzzy = iter(await trigram_snippets(conn, [r["body"] for r in ranked if not r["exact"]], req.query, snippet_chars))
            results = [ArchiveHit(**dict(allowed[row["version_id"]][0]), snippet=next(exact if row["exact"] else fuzzy))
                       for row in ranked]
    return ArchiveSearchResponse(results=results, status=Status(), trace_id=trace_id)
