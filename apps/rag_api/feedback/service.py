"""신고를 저장하고(개인정보는 회사 설정대로) 답변의 근거를 접수 원장에 기록. 답변을 누구에게 가릴지는 읽을 때 검수자의 권한과 그때의 설정으로 정함(`review`, 22차 37줄)."""
from collections.abc import Collection
from dataclasses import dataclass
from typing import get_args
from uuid import UUID

from rag_api.contracts.feedback import FeedbackAccepted, FeedbackRequest, FeedbackType
from rag_api.documents.service import HEAD_CHARS, parse_chunk_id
from rag_api.knowledge_engine.acl import acl_predicate, active_packs, render
from rag_api.qa.trail_store import Link, link, move_later
from rag_shared import metrics
from rag_shared.cleanse import protect_pii
from rag_shared.current_version import today_kst
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader, can_open_version
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy

metrics.feedback_types(get_args(FeedbackType))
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


async def readable(conn, who: Reader, ids: list[str]) -> dict[str, UUID]:
    """조각 번호 → 이 사람(신고한 사람 · 표시하는 검수자)이 지금 읽을 수 있는 그 판. 못 읽는 것과 없는 것은 똑같이 빠짐."""
    if not ids:
        return {}
    docs, versions = zip(*map(parse_chunk_id, ids), strict=True)
    sql, args = render(READABLE_SQL, where=acl_predicate(who, active_packs(who.ctx, False), today_kst(), gate=Gate.READ),
                       head=HEAD_CHARS, ids=ids, docs=docs, versions=versions)
    return {row["chunk_id"]: row["version_id"] for row in await conn.fetch(sql, *args) if can_open_version(who.reads, row)}


def _left_out(link: Link, cited: Collection[UUID | None]) -> list[tuple[None, UUID | None]]:
    """답변에 보였는데 신고에 적히지 않은 근거: 조각 번호 없이 판만. 답변을 잇다 실패했으면 있었는지 모르므로 판도 없는 칸 하나."""
    if link.found is None:
        return [(None, None)]
    return [(None, version_id) for version_id in dict.fromkeys(doc.version_id for doc in link.shown) if version_id not in cited]


async def _citations(conn, who: Reader, ids: list[str], link: Link) -> list[tuple[str | None, UUID | None]]:
    """저장할 (조각 번호, 판 번호). 번호로 적는 것은 신고한 사람이 지금 읽을 수 있거나 이어진 자기 답변이 보여 준 판뿐이고, 나머지는 모두 NULL:
    짐작한 번호를 검수 화면에서 열어 못 보는 문서가 있는지 알 수 없음(서비스 기획서 v2.0 46 · 47줄)."""
    shown = {(doc.doc_id, doc.doc_version): doc.version_id for doc in link.shown}
    known = {chunk_id: shown[key] for chunk_id in ids if (key := parse_chunk_id(chunk_id)) in shown} | await readable(conn, who, ids)
    return [(chunk_id, known[chunk_id]) if chunk_id in known else (None, None) for chunk_id in ids]


def protect_texts(fields: dict[str, str | None], policy: InputPiiPolicy) -> tuple[dict[str, str | None], list[str]]:
    """신고 입력 개인정보 두 단계(처리 메모는 늘, 접수는 회사가 켰을 때만: 설정 `input_pii_policy.feedback`): 막을 것은 그 필드로 400, 가린 것이 있으면 경고 하나."""
    texts = {}
    warnings = []
    for field, text in fields.items():
        texts[field], blocked, masked = protect_pii(text, policy.block_types, policy.person_titles) if text is not None else (None, (), False)
        if blocked:
            raise ApiError(400, "VALIDATION_FAILED", "신고 입력에 저장할 수 없는 개인정보가 있습니다.",
                           {"field": field, "issues": [f"DATA:PII_IN_REASON:{kind}" for kind in blocked]})
        if masked:
            warnings = ["WARN:PII_IN_REASON"]
    return texts, warnings


@dataclass(frozen=True)
class FeedbackSettings:
    """접수 하나가 쓰는 회사 설정: 요청에 고정한 스냅샷의 값."""
    pii_policy: InputPiiPolicy
    record_mode: str  # `answer_record.mode`


async def submit(pool, body: FeedbackRequest, who: Reader, trace_id: str, *, settings: FeedbackSettings) -> FeedbackAccepted:
    texts, warnings = {field: getattr(body, field) for field in ("question", "answer", "comment")}, []
    if settings.pii_policy.feedback == "protect":
        texts, warnings = protect_texts(texts, settings.pii_policy)
    ctx = who.ctx

    async with pool.acquire() as conn, conn.transaction():
        answer = await link(conn, ctx.user_id, body.answer_trace_id, settings.record_mode)
        cited = await _citations(conn, who, body.cited_chunk_ids, answer)
        cited += _left_out(answer, [version_id for _, version_id in cited])
        feedback_id = await conn.fetchval(LINKED_INSERT_SQL if answer.found else INSERT_SQL, ctx.user_id, ctx.dept_code, ctx.active_pack,
                                          texts["question"], texts["answer"], texts["comment"], body.feedback_type,
                                          [chunk_id for chunk_id, _ in cited], [version_id for _, version_id in cited], *((body.answer_trace_id,) if answer.found else ()))
    metrics.feedback_received(body.feedback_type)
    if answer.found is None:  # 신고가 커밋된 뒤에만: 되돌아갔으면 여기 오지 않음
        move_later(pool, ctx.user_id, body.answer_trace_id)
    return FeedbackAccepted(feedback_id=feedback_id, warnings=warnings, trace_id=trace_id)
