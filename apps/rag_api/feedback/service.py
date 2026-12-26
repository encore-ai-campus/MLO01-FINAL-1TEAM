"""신고 입력을 보호하고 답변의 근거를 접수 원장에 기록. 확인하지 못한 근거는 `NULL` 로 남겨, 검수자에게 답변을 가림(22차 37 · 65줄)."""
from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

from rag_api.contracts.feedback import FeedbackAccepted, FeedbackRequest
from rag_api.documents.service import HEAD_CHARS, parse_chunk_id
from rag_api.knowledge_engine.acl import acl_predicate, active_packs, render
from rag_api.qa.trail_store import Link, link, move_later
from rag_shared import metrics
from rag_shared.cleanse import protect_pii
from rag_shared.current_version import today_kst
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader, can_view_version
from rag_shared.policy.protection import Gate, department_only
from rag_shared.version_header import header_or_empty

# 인용한 판 가운데 신고한 사람이 지금 읽을 수 있는 문서의 것. 지난 판은 머리말도 봄
READABLE_SQL = """
SELECT cited.chunk_id, lv.version_id, d.security_level, lv.version_id = v.version_id AS is_current,
       CASE WHEN lv.version_id <> v.version_id THEN left(lv.raw_markdown, {head}) END AS head
FROM unnest({ids}::text[], {docs}::text[], {versions}::text[]) AS cited(chunk_id, doc_id, doc_version)
JOIN document d ON d.doc_id = cited.doc_id
JOIN document_version v ON v.version_id = d.current_version_id AND v.doc_id = d.doc_id
JOIN document_version lv ON lv.doc_id = d.doc_id AND lv.doc_version = cited.doc_version AND lv.version_status IN ('active', 'archived')
WHERE {where}
"""
INSERT_SQL = """
INSERT INTO answer_feedback
    (user_id, dept_code, knowledge_pack, query_text, answer_snapshot, comment, feedback_type,
     cited_chunk_ids, cited_version_ids)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
RETURNING feedback_id
"""
# 이어진 신고만 이 칸을 씀: 칸이 없는 DB(증분 20261226_04 전)에서도 신고는 들어감
LINKED_INSERT_SQL = INSERT_SQL.replace("cited_version_ids)", "cited_version_ids, trace_id)").replace("$9)", "$9, $10)")


async def _readable(conn, who: Reader, ids: list[str]) -> dict[str, UUID]:
    """조각 번호 → 신고한 사람이 지금 읽을 수 있는 그 판. 못 읽는 것과 없는 것은 똑같이 빠짐."""
    if not ids:
        return {}
    docs, versions = zip(*map(parse_chunk_id, ids), strict=True)
    sql, args = render(READABLE_SQL, where=acl_predicate(who, active_packs(who.ctx, False), today_kst(), gate=Gate.READ),
                       head=HEAD_CHARS, ids=ids, docs=docs, versions=versions)
    return {row["chunk_id"]: row["version_id"] for row in await conn.fetch(sql, *args)
            if row["is_current"] or can_view_version(who.view, header_or_empty(row["head"]), row["security_level"])}


def _evidence_left_out(link: Link, cited: Collection[UUID], hide_levels: Collection[str]) -> bool:
    """신고에 적히지 않은 부서 문서(A · B급)의 판이 답변에 보였는지. 답변을 잇다 실패했으면 모르므로 있었다고 봄. C급은 회사가 가릴 등급으로
    골랐을 때만 셈: 고르지 않았으면 못 봐도 답변을 가리지 않음."""
    if link.found is None:
        return True
    return any(doc.version_id not in cited and any(department_only(level) or level in hide_levels for level in doc.levels) for doc in link.shown)


async def _citations(conn, who: Reader, ids: list[str], link: Link) -> list[tuple[str | None, UUID | None]]:
    """저장할 (조각 번호, 판 번호). 번호로 적는 것은 신고한 사람이 지금 읽을 수 있거나 이어진 자기 답변이 보여 준 판뿐이고, 나머지는 모두 NULL:
    짐작한 번호를 검수 화면에서 열어 못 보는 문서가 있는지 알 수 없음(서비스 기획서 v2.0 46 · 47줄)."""
    shown = {(doc.doc_id, doc.doc_version): doc.version_id for doc in link.shown}
    known = {chunk_id: shown[key] for chunk_id in ids if (key := parse_chunk_id(chunk_id)) in shown} | await _readable(conn, who, ids)
    return [(chunk_id, known[chunk_id]) if chunk_id in known else (None, None) for chunk_id in ids]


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
    hide_levels: Collection[str]  # `document_view_permissions.hide_answers_citing_levels`


async def submit(pool, body: FeedbackRequest, who: Reader, trace_id: str, *, settings: FeedbackSettings) -> FeedbackAccepted:
    texts, warnings = protect_texts({field: getattr(body, field) for field in ("question", "answer", "comment")}, settings.pii_block)
    ctx = who.ctx

    async with pool.acquire() as conn, conn.transaction():
        answer = await link(conn, ctx.user_id, body.answer_trace_id, settings.record_mode)
        cited = await _citations(conn, who, body.cited_chunk_ids, answer)
        if _evidence_left_out(answer, [version_id for _, version_id in cited if version_id], settings.hide_levels):
            cited.append((None, None))
        feedback_id = await conn.fetchval(LINKED_INSERT_SQL if answer.found else INSERT_SQL, ctx.user_id, ctx.dept_code, ctx.active_pack,
                                          texts["question"], texts["answer"], texts["comment"], body.feedback_type,
                                          [chunk_id for chunk_id, _ in cited], [version_id for _, version_id in cited], *((body.answer_trace_id,) if answer.found else ()))
    metrics.feedback_received(body.feedback_type)
    if answer.found is None:  # 신고가 커밋된 뒤에만: 되돌아갔으면 여기 오지 않음
        move_later(pool, ctx.user_id, body.answer_trace_id)
    return FeedbackAccepted(feedback_id=feedback_id, warnings=warnings, trace_id=trace_id)
