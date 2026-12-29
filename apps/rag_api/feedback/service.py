"""신고 입력을 보호하고 볼 수 있는 근거만 접수 원장에 기록."""
from collections.abc import Collection
from dataclasses import dataclass

from rag_api.auth.context import AuthContext
from rag_api.contracts.feedback import FeedbackAccepted, FeedbackRequest
from rag_api.documents.service import HEAD_CHARS, header_allows, parse_chunk_id
from rag_api.knowledge_engine.acl import acl_predicate, active_packs, render, visible_set
from rag_api.qa.trail_store import link, link_deadline, link_later, wait_for_answer
from rag_shared.cleanse import protect_pii
from rag_shared.current_version import today_kst
from rag_shared.errors import ApiError
from rag_shared.policy.protection import Gate, read_shield

CITATIONS_SQL = """
SELECT c.chunk_id, d.doc_id, lv.version_id, lv.doc_version, d.security_level,
       TRUE AS is_current, NULL::text AS head
FROM chunk c
JOIN document_version lv ON lv.version_id = c.version_id AND lv.doc_id = c.doc_id
JOIN document d ON d.doc_id = lv.doc_id
JOIN document_version v ON v.version_id = d.current_version_id AND v.doc_id = d.doc_id
WHERE {where} AND c.chunk_id = ANY({chunk_ids}::text[])
  AND lv.version_id = v.version_id AND lv.version_status = 'active'
UNION ALL
SELECT c.chunk_id, d.doc_id, lv.version_id, lv.doc_version, d.security_level,
       FALSE AS is_current, left(lv.raw_markdown, {head}) AS head
FROM chunk_history c
JOIN document_version lv ON lv.version_id = c.version_id AND lv.doc_id = c.doc_id
JOIN document d ON d.doc_id = lv.doc_id
JOIN document_version v ON v.version_id = d.current_version_id AND v.doc_id = d.doc_id
WHERE {where} AND c.chunk_id = ANY({chunk_ids}::text[])
  AND lv.version_id <> v.version_id AND lv.version_status = 'archived'
"""
INSERT_SQL = """
INSERT INTO answer_feedback
    (user_id, dept_code, knowledge_pack, query_text, answer_snapshot, comment, feedback_type,
     cited_chunk_ids, cited_version_ids)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
RETURNING feedback_id, created_at
"""
# 이어진 신고만 이 칸을 씀: 칸이 없는 DB(증분 20261226_04 전)에서도 신고는 들어감
LINKED_INSERT_SQL = INSERT_SQL.replace("cited_version_ids)", "cited_version_ids, trace_id)").replace("$9)", "$9, $10)")


async def _read_citations(conn, ctx: AuthContext, ids: list[str]):
    where = acl_predicate(ctx, active_packs(ctx, False), today_kst(), gate=Gate.READ)
    sql, args = render(CITATIONS_SQL, where=where, head=HEAD_CHARS, chunk_ids=ids)
    depts = visible_set(ctx)
    shield = read_shield(ctx)
    allowed = {}
    for row in await conn.fetch(sql, *args):
        chunk_id = row["chunk_id"]
        if parse_chunk_id(chunk_id) != (row["doc_id"], row["doc_version"]):
            continue
        if not row["is_current"] and not header_allows(row["head"], depts, shield, row["security_level"]):
            continue
        allowed[chunk_id] = row["version_id"]
    return allowed


def protect_texts(fields: dict[str, str | None], block: Collection[str]) -> tuple[dict[str, str | None], list[str]]:
    """신고 입력 개인정보 두 단계(접수 · 처리 메모 공용): 막을 것은 그 필드로 400, 가린 것이 있으면 경고 하나."""
    texts = {}
    warnings = []
    for field, text in fields.items():
        texts[field], blocked, masked = protect_pii(text, block) if text is not None else (None, (), False)
        if blocked:
            raise ApiError(400, "VALIDATION_FAILED", "신고 입력에 저장할 수 없는 개인정보가 있습니다.",
                           {"field": field, "issues": [f"DATA:PII_IN_REASON:{kind}" for kind in blocked]})
        if masked:
            warnings = ["WARN:PII_IN_REASON"]
    return texts, warnings


@dataclass(frozen=True)
class FeedbackSettings:
    """접수 하나가 쓰는 회사 설정: 요청에 고정한 스냅샷의 값."""
    pii_block: Collection[str]  # `input_pii_policy.block_types`
    record_mode: str  # `answer_record.mode`


async def submit(pool, body: FeedbackRequest, ctx: AuthContext, trace_id: str, *, settings: FeedbackSettings) -> FeedbackAccepted:
    texts, warnings = protect_texts({field: getattr(body, field) for field in ("question", "answer", "comment")}, settings.pii_block)

    answer = body.answer_trace_id if settings.record_mode != "off" else None  # 이을 답변의 번호
    linked = False
    async with pool.acquire() as conn, conn.transaction():
        allowed = await _read_citations(conn, ctx, body.cited_chunk_ids) if body.cited_chunk_ids else {}
        cited = [chunk_id for chunk_id in body.cited_chunk_ids if chunk_id in allowed]
        deadline = link_deadline()
        if answer:
            linked = await link(conn, ctx.user_id, answer, deadline)
        report = await conn.fetchrow(LINKED_INSERT_SQL if linked else INSERT_SQL, ctx.user_id, ctx.dept_code, ctx.active_pack,
                                     texts["question"], texts["answer"], texts["comment"], body.feedback_type,
                                     cited, [allowed[chunk_id] for chunk_id in cited], *((answer,) if linked else ()))
        if answer and linked is False:
            linked = await wait_for_answer(conn, ctx.user_id, answer, report, deadline)
    if linked is None:  # 신고가 커밋된 뒤에만: 되돌아갔으면 여기 오지 않음
        link_later(pool, ctx.user_id, answer, report, settings.record_mode)
    return FeedbackAccepted(feedback_id=report["feedback_id"], warnings=warnings, trace_id=trace_id)
