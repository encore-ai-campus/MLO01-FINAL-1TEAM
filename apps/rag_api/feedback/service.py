"""신고 입력을 보호하고 답변의 근거를 접수 원장에 기록. 확인하지 못한 근거는 `NULL` 로 남겨, 검수자에게 답변을 가림(22차 37 · 65줄)."""
from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.feedback import FeedbackAccepted, FeedbackRequest
from rag_api.documents.service import parse_chunk_id
from rag_api.qa.trail_store import Link, link, move_later
from rag_shared.cleanse import protect_pii
from rag_shared.errors import ApiError
from rag_shared.policy.protection import department_only

# 인용한 판. 신고한 사람이 지금 읽을 수 있는지는 보지 않고, 검수자마다 그 사람의 권한으로 다시 판정함(`review.judge`)
VERSIONS_SQL = """
SELECT cited.chunk_id, lv.version_id
FROM unnest($1::text[], $2::text[], $3::text[]) AS cited(chunk_id, doc_id, doc_version)
JOIN document_version lv ON lv.doc_id = cited.doc_id AND lv.doc_version = cited.doc_version AND lv.version_status IN ('active', 'archived')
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


async def _cited_versions(conn, ids: list[str]) -> dict[str, UUID]:
    """조각 번호 → 그 조각의 판. 게시된 적 있는 판이 없으면 빠짐."""
    if not ids:
        return {}
    docs, versions = zip(*map(parse_chunk_id, ids), strict=True)
    return {row["chunk_id"]: row["version_id"] for row in await conn.fetch(VERSIONS_SQL, ids, docs, versions)}


def _evidence_left_out(link: Link, ids: list[str]) -> bool:
    """신고에 적히지 않은 부서 문서(A · B급)의 근거가 답변에 있었는지. 답변을 잇다 실패했으면 모르므로 있었다고 봄. 전 직원이 읽는 문서는
    가릴 것이 없어 세지 않음."""
    if link.found is None:
        return True
    cited = {parse_chunk_id(chunk_id)[0] for chunk_id in ids}
    return any(doc.doc_id not in cited and any(map(department_only, doc.levels)) for doc in link.shown)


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

    async with pool.acquire() as conn, conn.transaction():
        found = await _cited_versions(conn, body.cited_chunk_ids)
        answer = await link(conn, ctx.user_id, body.answer_trace_id, settings.record_mode)
        cited: list[str | None] = [chunk_id if chunk_id in found else None for chunk_id in body.cited_chunk_ids]
        if _evidence_left_out(answer, body.cited_chunk_ids):
            cited.append(None)
        feedback_id = await conn.fetchval(LINKED_INSERT_SQL if answer.found else INSERT_SQL, ctx.user_id, ctx.dept_code, ctx.active_pack,
                                          texts["question"], texts["answer"], texts["comment"], body.feedback_type,
                                          cited, [chunk_id and found[chunk_id] for chunk_id in cited], *((body.answer_trace_id,) if answer.found else ()))
    if answer.found is None:  # 신고가 커밋된 뒤에만: 되돌아갔으면 여기 오지 않음
        move_later(pool, ctx.user_id, body.answer_trace_id)
    return FeedbackAccepted(feedback_id=feedback_id, warnings=warnings, trace_id=trace_id)
