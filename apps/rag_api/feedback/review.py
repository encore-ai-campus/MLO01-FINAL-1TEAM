"""신고 검수 큐와 그 페이지에 표시할 인용 메타데이터를 읽음."""
from datetime import UTC, datetime

from rag_api.auth.context import AuthContext
from rag_api.contracts.feedback_review import (
    DEFAULT_TYPES, ReviewCitation, ReviewListItem, ReviewListQuery, ReviewListResponse, ReviewReporter, review_cursor,
)
from rag_api.documents.service import CHUNK_ID, HEAD_CHARS, header_allows, version_level
from rag_api.knowledge_engine.acl import active_packs, visible_predicate, visible_set
from rag_shared.current_version import KST, current_predicate
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header

# 이관된 두 배열은 서로 독립적으로 정렬될 수 있고 청크 본문은 이미 정리됐을 수 있음.
LINEAGE_SQL = """
unnest(f.cited_chunk_ids) AS ids(chunk_id)
CROSS JOIN LATERAL regexp_match(ids.chunk_id, $?) AS matched(parts)
JOIN document_version lv ON lv.version_id = ANY(f.cited_version_ids)
    AND lv.doc_id = matched.parts[1] AND lv.doc_version = matched.parts[2]
JOIN document d ON d.doc_id = lv.doc_id
"""
LINEAGE = Sql(LINEAGE_SQL, (f"^{CHUNK_ID.pattern}$",))

PAGE_SQL = """
SELECT f.feedback_id, f.created_at, f.feedback_type, f.review_status, f.dept_code, f.query_text, f.comment,
       f.cited_chunk_ids, f.resolved_by, f.resolved_at, f.resolution_note, f.is_golden_candidate, f.golden_candidate_at,
       u.user_id AS reporter_id, u.name AS reporter_name
FROM answer_feedback f LEFT JOIN user_account u ON u.user_id = f.user_id
WHERE {where}
ORDER BY {ordering}
LIMIT {fetch_size}
"""

CITATIONS_SQL = """
SELECT f.feedback_id, f.created_at, ids.chunk_id, d.doc_id, d.title, d.dept_owner, d.security_level,
       lv.version_id = v.version_id AS is_current, ({visible}) AS document_allowed,
       CASE WHEN lv.version_id <> v.version_id THEN left(lv.raw_markdown, {head_chars}) END AS head
FROM answer_feedback f
JOIN unnest({feedback_ids}::uuid[], {created_ats}::timestamptz[]) AS page(feedback_id, created_at)
  ON f.feedback_id = page.feedback_id AND f.created_at = page.created_at
CROSS JOIN {lineage}
JOIN document_version v ON v.version_id = d.current_version_id AND v.doc_id = d.doc_id
WHERE {current} AND d.knowledge_pack = ANY({packs}::text[])
  AND lv.version_status IN ('active', 'archived')
"""


def _quarter_start(index: int) -> datetime:
    year, quarter = divmod(index, 4)
    return datetime(year, quarter * 3 + 1, 1, tzinfo=UTC)


def _page_query(filters: ReviewListQuery, ctx: AuthContext, now: datetime):
    quarter = now.year * 4 + (now.month - 1) // 3
    where = Sql("f.created_at >= $? AND f.created_at < $? AND f.review_status = ANY($?::text[])",
                (_quarter_start(quarter - 3), _quarter_start(quarter + 1), filters.status.split(",")))
    types = filters.type or (None if filters.golden else DEFAULT_TYPES)
    if types is not None:
        where += Sql(" AND f.feedback_type = ANY($?::text[])", (types.split(","),))
    if filters.golden:
        where += Sql(" AND f.is_golden_candidate")
    if ctx.role == "DEPT_MANAGER":
        where += Sql(" AND EXISTS (SELECT 1 FROM ") + LINEAGE + Sql(" WHERE d.dept_owner = $?)", (ctx.dept_code,))
    if filters.sort == "newest":
        compare, ordering = "<", "f.created_at DESC, f.feedback_id DESC"
    else:
        compare, ordering = ">", "f.created_at ASC, f.feedback_id ASC"
    if key := filters.cursor_key():
        where += Sql(f" AND (f.created_at, f.feedback_id) {compare} ($?, $?)", key)
    return render(PAGE_SQL, where=where, ordering=Sql(ordering), fetch_size=filters.limit + 1)


def _citation(row, depts, own) -> ReviewCitation:
    hidden = ReviewCitation(chunk_id=row["chunk_id"])
    document_level = target_level = row["security_level"]
    target_allowed = True
    if not row["is_current"]:
        head = row["head"]
        try:
            meta, _ = split_header(head)
            allowed_depts = meta.get("allowed_depts")
            if not isinstance(allowed_depts, list) or not allowed_depts or not all(isinstance(dept, str) for dept in allowed_depts):
                return hidden
            target_level = version_level(meta, document_level)
            target_allowed = header_allows(head, depts, own, document_level)
        except (ValueError, RecursionError):
            return hidden
    if row["document_allowed"] and target_allowed:
        return ReviewCitation(chunk_id=row["chunk_id"], doc_id=row["doc_id"], title=row["title"], dept_owner=row["dept_owner"])
    if "A" not in (document_level, target_level) and "B" in (document_level, target_level):
        hidden.dept_owner = row["dept_owner"]
    return hidden


async def list_feedback(pool, filters: ReviewListQuery, ctx: AuthContext, trace_id: str) -> ReviewListResponse:
    now = datetime.now(UTC)
    sql, args = _page_query(filters, ctx, now)
    cited = {}
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        rows = await conn.fetch(sql, *args)
        page = rows[:filters.limit]
        if any(row["cited_chunk_ids"] for row in page):
            packs = active_packs(ctx, False)
            sql, args = render(CITATIONS_SQL, lineage=LINEAGE, packs=packs, visible=visible_predicate(ctx, packs),
                               current=current_predicate(now.astimezone(KST).date()), head_chars=HEAD_CHARS,
                               feedback_ids=[row["feedback_id"] for row in page],
                               created_ats=[row["created_at"] for row in page])
            depts = visible_set(ctx)
            own = [dept for dept in (ctx.dept_code, *ctx.extra_depts) if dept]
            cited = {(row["created_at"], row["feedback_id"], row["chunk_id"]): _citation(row, depts, own)
                     for row in await conn.fetch(sql, *args)}

    feedback = [ReviewListItem(
        feedback_id=row["feedback_id"], created_at=row["created_at"].astimezone(KST),
        feedback_type=row["feedback_type"], review_status=row["review_status"],
        reporter=ReviewReporter(user_id=row["reporter_id"], name=row["reporter_name"], dept_code=row["dept_code"]),
        question=row["query_text"], comment=row["comment"],
        cited=[cited.get((row["created_at"], row["feedback_id"], chunk_id)) or ReviewCitation(chunk_id=chunk_id)
               for chunk_id in row["cited_chunk_ids"] if chunk_id is not None],
        resolved_by=row["resolved_by"], resolved_at=row["resolved_at"].astimezone(KST) if row["resolved_at"] else None,
        resolution_note=row["resolution_note"], is_golden_candidate=row["is_golden_candidate"],
        golden_candidate_at=row["golden_candidate_at"].astimezone(KST) if row["golden_candidate_at"] else None,
    ) for row in page]
    next_cursor = review_cursor(filters.sort, page[-1]["created_at"], page[-1]["feedback_id"]) if len(rows) > len(page) else None
    return ReviewListResponse(feedback=feedback, next_cursor=next_cursor, trace_id=trace_id)
