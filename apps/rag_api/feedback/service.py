"""신고 입력을 보호하고 볼 수 있는 근거만 접수 원장에 기록."""
from rag_api.auth.context import AuthContext
from rag_api.contracts.feedback import FeedbackAccepted, FeedbackRequest
from rag_api.documents.service import HEAD_CHARS, header_allows, parse_chunk_id
from rag_api.knowledge_engine.acl import acl_predicate, active_packs, render, visible_set
from rag_shared.cleanse import protect_pii
from rag_shared.current_version import today_kst
from rag_shared.errors import ApiError

CITATIONS_SQL = """
SELECT c.chunk_id, d.doc_id, lv.version_id, lv.doc_version, d.security_level,
       lv.version_id = v.version_id AS is_current,
       CASE WHEN lv.version_id <> v.version_id THEN left(lv.raw_markdown, {head}) END AS head
FROM chunk c
JOIN document_version lv ON lv.version_id = c.version_id AND lv.doc_id = c.doc_id
JOIN document d ON d.doc_id = lv.doc_id
JOIN document_version v ON v.version_id = d.current_version_id AND v.doc_id = d.doc_id
WHERE {where} AND c.chunk_id = ANY({chunk_ids}::text[]) AND lv.version_status IN ('active', 'archived')
"""
INSERT_SQL = """
INSERT INTO answer_feedback
    (user_id, dept_code, knowledge_pack, query_text, answer_snapshot, comment, feedback_type,
     cited_chunk_ids, cited_version_ids)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
RETURNING feedback_id
"""


async def _read_citations(conn, ctx: AuthContext, ids: list[str]):
    where = acl_predicate(ctx, active_packs(ctx, False), today_kst())
    sql, args = render(CITATIONS_SQL, where=where, head=HEAD_CHARS, chunk_ids=ids)
    depts = visible_set(ctx)
    own = [d for d in (ctx.dept_code, *ctx.extra_depts) if d]
    return {
        r["chunk_id"]: r["version_id"] for r in await conn.fetch(sql, *args)
        if parse_chunk_id(r["chunk_id"]) == (r["doc_id"], r["doc_version"])
        and (r["is_current"] or header_allows(r["head"], depts, own, r["security_level"]))
    }


async def submit(pool, body: FeedbackRequest, ctx: AuthContext, trace_id: str) -> FeedbackAccepted:
    texts = {}
    warnings = []
    for field in ("question", "answer", "comment"):
        text = getattr(body, field)
        if text is not None:
            text, blocked, masked = protect_pii(text)
            if blocked:
                raise ApiError(400, "VALIDATION_FAILED", "신고 입력에 저장할 수 없는 개인정보가 있습니다.",
                               {"field": field, "issues": [f"DATA:PII_IN_REASON:{kind}" for kind in blocked]})
            if masked:
                warnings = ["WARN:PII_IN_REASON"]
        texts[field] = text

    async with pool.acquire() as conn, conn.transaction():
        allowed = await _read_citations(conn, ctx, body.cited_chunk_ids) if body.cited_chunk_ids else {}
        cited = [chunk_id for chunk_id in body.cited_chunk_ids if chunk_id in allowed]
        feedback_id = await conn.fetchval(INSERT_SQL, ctx.user_id, ctx.dept_code, ctx.active_pack,
                                          texts["question"], texts["answer"], texts["comment"], body.feedback_type,
                                          cited, [allowed[chunk_id] for chunk_id in cited])
    return FeedbackAccepted(feedback_id=feedback_id, warnings=warnings, trace_id=trace_id)
