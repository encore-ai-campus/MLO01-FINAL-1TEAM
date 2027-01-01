"""Search the text of readable versions independently of chunk retention."""
import json
import re
from datetime import date
from html import escape
from uuid import uuid4

from rag_api.contracts.common import Status
from rag_api.contracts.search import ArchiveHit, ArchiveSearchRequest, ArchiveSearchResponse
from rag_api.documents.service import HEAD_CHARS
from rag_api.knowledge_engine.acl import acl_predicate, active_packs
from rag_api.knowledge_engine.ports import ArchiveQuery
from rag_api.search.service import term_cards
from rag_shared.current_version import today_kst
from rag_shared.policy.document_view import Reader, Viewer, can_open_version, readable_depts, version_level
from rag_shared.policy.protection import Gate, withheld
from rag_shared.source_check import is_nonempty_title
from rag_shared.sql import Sql, render
from rag_shared.tokenize import tokenize_ko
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

# Versions without chunks only. They are picked first (MATERIALIZED): left to itself PostgreSQL parses the text of every readable
# version before it looks whether the version has chunks.
CHUNKLESS_CANDIDATE_SQL = """
WITH chunkless AS MATERIALIZED (
    SELECT lv.version_id, lv.version_id = v.version_id AS is_current, d.doc_id, d.title, d.doc_type, d.security_level
    FROM document_version lv JOIN document d ON d.doc_id = lv.doc_id
                             JOIN document_version v ON v.version_id = d.current_version_id
    WHERE {where} AND CASE WHEN lv.version_id = v.version_id
                           THEN NOT EXISTS (SELECT FROM chunk c WHERE c.version_id = lv.version_id)
                           ELSE lv.version_status = 'archived' AND NOT EXISTS (SELECT FROM chunk_history c WHERE c.version_id = lv.version_id) END
)
SELECT version_id, lv.doc_version, lv.version_status, lv.effective_from, lv.effective_to, is_current,
       left(lv.raw_markdown, {head_chars}) AS head, chunkless.doc_id, title, doc_type, security_level
FROM chunkless JOIN document_version lv USING (version_id)
WHERE to_tsvector('simple', lv.raw_markdown) @@ plainto_tsquery('simple', {query}) OR lv.raw_markdown %> {query}::text
"""

LEXEMES_SQL = "SELECT coalesce(array_agg(lexeme), '{}') FROM unnest(to_tsvector('simple', $1))"

# Versions whose stored chunk tokens hold every query lexeme (across chunks); score = sum of each chunk's OR-query rank.
# The readable versions come first, so words of versions the reader cannot open do not change the time. Each tsv is unpacked once
# (`|| ''` behind OFFSET 0) instead of once per lexeme, and only versions holding every lexeme are ranked.
# IS TRUE keeps that IN out of the joins: PostgreSQL expects a few hits and would read all of them again for every version.
CHUNK_SQL = """
WITH terms AS MATERIALIZED (
    SELECT array_agg(quote_literal(term)::tsquery) AS each, string_agg(quote_literal(term), ' | ')::tsquery AS any
    FROM unnest({lexemes}::text[]) AS term
), readable AS MATERIALIZED (
    SELECT lv.version_id, lv.version_id = v.version_id AS is_current
    FROM document_version lv JOIN document d ON d.doc_id = lv.doc_id
                             JOIN document_version v ON v.version_id = d.current_version_id
    WHERE {where} AND lv.version_status = CASE WHEN lv.version_id = v.version_id THEN 'active' ELSE 'archived' END
), hits AS (
    SELECT c.version_id, c.chunk_id, c.chunk_index, c.tsv,
           ARRAY(SELECT n FROM (SELECT c.tsv || ''::tsvector AS tsv OFFSET 0) AS opened, unnest(terms.each) WITH ORDINALITY AS term(query, n)
                 WHERE opened.tsv @@ term.query) AS found
    FROM terms, readable JOIN chunk c USING (version_id) WHERE is_current AND c.tsv @@ terms.any
    UNION ALL
    SELECT c.version_id, c.chunk_id, c.chunk_index, c.tsv,
           ARRAY(SELECT n FROM (SELECT c.tsv || ''::tsvector AS tsv OFFSET 0) AS opened, unnest(terms.each) WITH ORDINALITY AS term(query, n)
                 WHERE opened.tsv @@ term.query) AS found
    FROM terms, readable JOIN chunk_history c USING (version_id) WHERE NOT is_current AND c.tsv @@ terms.any
), covered AS (
    SELECT version_id FROM hits, unnest(found) AS n
    GROUP BY version_id HAVING count(DISTINCT n) = (SELECT cardinality(each) FROM terms)
), ranked AS (
    SELECT version_id, sum(score) AS score, (array_agg(chunk_id ORDER BY score DESC, chunk_index))[1] AS best_chunk
    FROM (SELECT hits.*, ts_rank_cd(hits.tsv, terms.any) AS score FROM hits, terms
          WHERE (version_id IN (SELECT version_id FROM covered)) IS TRUE) AS scored
    GROUP BY version_id
)
SELECT lv.version_id, lv.doc_version, lv.version_status, lv.effective_from, lv.effective_to,
       lv.version_id = v.version_id AS is_current, d.doc_id, d.title, d.doc_type, d.security_level,
       ranked.score, ranked.best_chunk
FROM ranked JOIN document_version lv ON lv.version_id = ranked.version_id
            JOIN document d ON d.doc_id = lv.doc_id
            JOIN document_version v ON v.version_id = d.current_version_id
ORDER BY ranked.score DESC, lv.effective_from DESC, d.doc_id, lv.doc_version, lv.version_id
"""

HEADS_SQL = "SELECT version_id, left(raw_markdown, $2) FROM document_version WHERE version_id = ANY($1::uuid[])"

# A chunk tsv starts with the version title's positions (tsv_source). A lexeme also in that title counts only when
# some chunk of the version has it after the title's last position.
CHUNK_CHECK_SQL = """
WITH inputs AS MATERIALIZED (
    SELECT input.version_id, input.chunk_id, title.tsv, title.last
    FROM unnest({version_ids}::uuid[], {chunk_ids}::text[], {titles}::text[]) AS input(version_id, chunk_id, title_tokens)
    CROSS JOIN LATERAL (
        SELECT tsv, (SELECT coalesce(max(at), 0) FROM unnest(tsv) AS word, unnest(word.positions) AS at) AS last
        FROM to_tsvector('simple', input.title_tokens) AS tsv
    ) AS title
)
SELECT c.version_id, c.content, NOT EXISTS (
           SELECT FROM unnest(inputs.tsv) AS word
           WHERE word.lexeme = ANY({lexemes}::text[])
             AND NOT EXISTS (SELECT FROM chunk own, unnest(own.tsv) AS term, unnest(term.positions) AS at
                             WHERE own.version_id = c.version_id AND term.lexeme = word.lexeme AND at > inputs.last)
       ) AS beyond_title
FROM inputs
JOIN chunk c ON c.chunk_id = inputs.chunk_id AND c.version_id = inputs.version_id
JOIN document_version lv ON lv.version_id = c.version_id
JOIN document d ON d.doc_id = lv.doc_id
JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND lv.version_id = v.version_id AND lv.version_status = 'active'
UNION ALL
SELECT c.version_id, c.content, NOT EXISTS (
           SELECT FROM unnest(inputs.tsv) AS word
           WHERE word.lexeme = ANY({lexemes}::text[])
             AND NOT EXISTS (SELECT FROM chunk_history own, unnest(own.tsv) AS term, unnest(term.positions) AS at
                             WHERE own.version_id = c.version_id AND term.lexeme = word.lexeme AND at > inputs.last)
       ) AS beyond_title
FROM inputs
JOIN chunk_history c ON c.chunk_id = inputs.chunk_id AND c.version_id = inputs.version_id
JOIN document_version lv ON lv.version_id = c.version_id
JOIN document d ON d.doc_id = lv.doc_id
JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND lv.version_id <> v.version_id AND lv.version_status = 'archived'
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


def archive_where(req: ArchiveSearchRequest, who: Reader, today: date) -> Sql:
    where = acl_predicate(who, active_packs(who.ctx, False), today, gate=Gate.DERIVE)
    if req.doc_id is not None:
        where += Sql(" AND d.doc_id = $?", (req.doc_id,))
    if req.as_of_date is not None:
        where += Sql(" AND lv.effective_from <= $? AND (lv.effective_to IS NULL OR lv.effective_to >= $?)",
                     (req.as_of_date, req.as_of_date))
    return where


def candidate_query(req: ArchiveSearchRequest, who: Reader, today: date, chunkless: bool = False):
    return render(CHUNKLESS_CANDIDATE_SQL if chunkless else CANDIDATE_SQL,
                  where=archive_where(req, who, today), head_chars=HEAD_CHARS, query=req.query)


def body_start(row, v: Viewer) -> tuple[int, dict] | None:
    """Where the body starts and the header read once for every check; None when the version stays closed."""
    head = row["head"]
    try:
        meta, tail = split_header(head)
    except (ValueError, RecursionError):
        return None
    if head.startswith(("---\n", "---\r")) and not meta:
        return None  # The opener exists, but there is no readable header within HEAD_CHARS.
    if withheld(version_level(meta, row["security_level"])):
        return None
    if not (row["is_current"] or readable_depts(meta)):
        return None  # Its former grade is unknown and may be A, which this search never returns (contract 4.14).
    if not can_open_version(v, row, meta):
        return None
    return len(head) - len(tail) + 1, meta  # PostgreSQL substr is 1-based.


async def full_text_snippets(conn, bodies: list[str], query: str, snippet_chars: int) -> list[str]:
    if not bodies:
        return []
    # PostgreSQL only picks the place; chunk_snippet cuts, escapes and marks it. The markers must be absent from the source.
    nonce = uuid4().hex
    while any(nonce in body for body in bodies):
        nonce = uuid4().hex
    start, stop = f"match_{nonce}_start", f"match_{nonce}_stop"
    # A word is more than two characters with its space, so half as many words fill the snippet. Without MaxFragments=1, MaxWords does not widen it.
    options = f"StartSel={start}, StopSel={stop}, MaxFragments=1, MaxWords={max(35, snippet_chars // 2)}"
    marked = re.compile(f"{start}(.*?){stop}", re.S)
    rows = await conn.fetch(HEADLINES_SQL, bodies, query, options)
    return [chunk_snippet(marked.sub(r"\1", row[0]), marked.findall(row[0]), snippet_chars) for row in rows]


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


def chunk_snippet(content: str, tokens: list[str], snippet_chars: int) -> str:
    """Mark the query tokens' text around the first one in the chunk; without that text, show the chunk's start."""
    words = "|".join(map(re.escape, sorted(set(tokens), key=len, reverse=True)))
    first = re.search(words, content, re.I) if words else None
    if first is None:
        return escape(content[:snippet_chars]) + ("…" if len(content) > snippet_chars else "")
    context = max(0, snippet_chars - (first.end() - first.start()))
    left, right = max(0, first.start() - context // 2), min(len(content), first.end() + (context + 1) // 2)
    parts = re.split(f"({words})", content[left:right], flags=re.I)
    return (("…" if left else "") + "".join(f"<mark>{escape(p)}</mark>" if i % 2 else escape(p) for i, p in enumerate(parts))
            + ("…" if right < len(content) else ""))


async def chunk_hits(conn, req, who, today, tokens, lexemes, snippet_chars) -> list[ArchiveHit]:
    """Versions with chunks, best first; header and title checks run in that order only until `limit` versions pass."""
    where = archive_where(req, who, today)
    sql, args = render(CHUNK_SQL, where=where, lexemes=lexemes)
    cursor = await conn.cursor(sql, *args)
    hits, batch, title_tokens = [], req.limit, {}
    while len(hits) < req.limit and (rows := await cursor.fetch(batch)):
        batch *= 2  # Title-only words fail whole batches; doubling saves round trips and still checks every version in rank order.
        heads = dict(await conn.fetch(HEADS_SQL, [row["version_id"] for row in rows], HEAD_CHARS))
        allowed = []
        for row in rows:
            row = {**row, "head": heads[row["version_id"]]}
            if (header := body_start(row, who.reads)) is None:
                continue
            meta = header[1]
            # shortcut: 제목에만 있는 흔한 말은 후보 판마다 머리말을 읽어 판 수에 비례함, 2단계에서 제목 몫 끝 위치를 저장하면 SQL 로 거름
            title = meta["title"] if is_nonempty_title(meta.get("title")) else row["title"]
            if title not in title_tokens:  # Same title choice as the chunk tsv (version_index_inputs).
                title_tokens[title] = " ".join(tokenize_ko(title))
            allowed.append((row, title_tokens[title]))
        if not allowed:
            continue
        sql, args = render(CHUNK_CHECK_SQL, where=where, lexemes=lexemes, version_ids=[row["version_id"] for row, _ in allowed],
                           chunk_ids=[row["best_chunk"] for row, _ in allowed], titles=[title for _, title in allowed])
        checked = {row["version_id"]: row for row in await conn.fetch(sql, *args)}
        for row, _ in allowed:
            if (check := checked.get(row["version_id"])) and check["beyond_title"] and len(hits) < req.limit:
                hits.append(ArchiveHit(**row, snippet=chunk_snippet(check["content"], tokens, snippet_chars)))
    return hits


async def text_hits(conn, req, who, today, snippet_chars, limit, chunkless) -> list[ArchiveHit]:
    """Versions searched in their text: those without chunks, or every version when the query has no tokens."""
    sql, args = candidate_query(req, who, today, chunkless)
    allowed = {}
    for row in await conn.fetch(sql, *args):
        if (header := body_start(row, who.reads)) is not None:
            allowed[row["version_id"]] = (row, header[0])
    if not allowed:
        return []
    starts = [first for _, first in allowed.values()]
    ranked = await conn.fetch(RANK_SQL, list(allowed), starts, req.query, limit)
    exact = iter(await full_text_snippets(conn, [r["body"] for r in ranked if r["exact"]], req.query, snippet_chars))
    fuzzy = iter(await trigram_snippets(conn, [r["body"] for r in ranked if not r["exact"]], req.query, snippet_chars))
    return [ArchiveHit(**dict(allowed[row["version_id"]][0]), snippet=next(exact if row["exact"] else fuzzy)) for row in ranked]


async def search(pool, query: ArchiveQuery, who: Reader) -> ArchiveSearchResponse:
    req = query.body
    today = query.today or today_kst()
    snippet_chars = query.tuning.display.snippet_chars
    tokens = tokenize_ko(req.query)  # The chunk tsv unit, as in the basic search; no dictionary expansion.
    results = []
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        # shortcut: 같은 문장 6번째부터 일반 계획이 GIN 을 버려 이 검색만 매번 값으로 계획을 짬. 일반 계획에서도 색인을 쓰게 SQL 을 고쳐 쓰는
        # 최적화는 추후 필요 시(계획 비용이 커질 때 · 다른 경로에서 같은 약점 확인 · 2단계로 SQL 을 다시 짤 때)
        await conn.execute("SET LOCAL plan_cache_mode = force_custom_plan")
        lexemes = await conn.fetchval(LEXEMES_SQL, " ".join(tokens)) if tokens else []
        if lexemes:
            results = await chunk_hits(conn, req, who, today, tokens, lexemes, snippet_chars)
        if len(results) < req.limit:  # Versions with chunks come first, so skipping this when they fill `limit` keeps the result.
            results += await text_hits(conn, req, who, today, snippet_chars, req.limit - len(results), bool(lexemes))
    cards = term_cards(req.query, who, active_packs(who.ctx, False))
    return ArchiveSearchResponse(results=results, term_cards=cards, status=Status(), trace_id=query.trace_id)
