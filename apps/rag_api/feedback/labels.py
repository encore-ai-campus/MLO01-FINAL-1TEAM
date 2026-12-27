"""검수자의 표시: 넘긴 근거가 충분했는지, 후보 가운데 어느 조각에 답이 있었는지. 나중에 모델이 배우는 자료이고 신고 행에만 남음.

후보의 번호는 DB 함수(`fn_answer_candidates`)가 줌: 서버 계정은 답변 기록을 읽지 못함. 검수자가 열 수 있는 조각만 보이고 받으며,
못 여는 조각이 후보에 있었다는 것은 어디에도 드러내지 않음.
"""
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from rag_api.contracts.feedback_review import FeedbackUpdateRequest
from rag_api.feedback.service import readable
from rag_api.knowledge_engine.acl import acl_predicate, active_packs, render
from rag_shared.current_version import today_kst
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader
from rag_shared.policy.protection import Gate

if TYPE_CHECKING:  # `detail` 이 이 파일을 부름
    from rag_api.feedback.detail import Loaded

# 보이지 않은 후보가 있는 검수자의 "보이는 것 가운데는 없음"(`[]`)을 적는 빈 글. 응답은 그대로 `[]`(다르면 못 여는 조각이 있었다는 것이 드러남), 자료에서는 못 본 조각까지 틀렸다고 하지 않음
NONE_OF_MINE = ""
CANDIDATES_SQL = "SELECT chunk_id FROM fn_answer_candidates($1)"
# 고를 수 있는지는 `readable` 이 정하고, 제목을 읽을 때 열람 조건을 다시 걺
NAMED_SQL = """
SELECT asked.chunk_id, d.doc_id, d.title, coalesce(c.section_path, ch.section_path) AS section_path
FROM unnest({ids}::text[], {versions}::uuid[]) WITH ORDINALITY AS asked(chunk_id, version_id, at)
JOIN document_version lv ON lv.version_id = asked.version_id
JOIN document d ON d.doc_id = lv.doc_id
JOIN document_version v ON v.version_id = d.current_version_id AND v.doc_id = d.doc_id
LEFT JOIN chunk c ON c.version_id = lv.version_id AND c.chunk_id = asked.chunk_id
LEFT JOIN chunk_history ch ON ch.version_id = lv.version_id AND ch.chunk_id = asked.chunk_id
WHERE {where}
ORDER BY asked.at
"""


@dataclass(frozen=True)
class Choices:
    """검수자가 고를 수 있는 후보와, 이 사람이 열 수 있는 조각의 번호(전에 고른 것까지)."""
    rows: tuple[dict, ...] = ()
    open_ids: Collection[str] = ()
    all_shown: bool = True  # 답변의 후보가 모두 이 사람에게 보이는지. 응답에 내지 않음

    def shown(self, useful: list[str] | None) -> list[str] | None:
        """이 사람에게 보일 값. 못 여는 조각만 있으면 고르지 않은 것과 같음."""
        if not useful:
            return useful
        seen = [chunk_id for chunk_id in useful if chunk_id in self.open_ids]
        return seen if seen or NONE_OF_MINE in useful else None


async def choices(conn, who: Reader, trace_id: str | None, useful: list[str] | None) -> Choices:
    if trace_id is None:  # 이어지지 않은 신고
        return Choices()
    found = [row["chunk_id"] for row in await conn.fetch(CANDIDATES_SQL, trace_id)]
    known: dict[str, UUID] = await readable(conn, who, list(dict.fromkeys([*found, *filter(None, useful or ())])))
    ids = [chunk_id for chunk_id in found if chunk_id in known]
    if not ids:
        return Choices(open_ids=known.keys(), all_shown=not found)
    sql, args = render(NAMED_SQL, where=acl_predicate(who, active_packs(who.ctx, False), today_kst(), gate=Gate.READ), ids=ids, versions=[known[chunk_id] for chunk_id in ids])
    rows = tuple(map(dict, await conn.fetch(sql, *args)))
    return Choices(rows, known.keys(), len(rows) == len(found))


def label_changes(loaded: "Loaded", body: FeedbackUpdateRequest, by: UUID) -> dict:
    """표시 가운데 바뀌는 열. 좋아요와 끝난 신고에도 받음: 나쁜 답만 모이면 "충분"의 예가 없음."""
    row = loaded.row
    label = body.evidence_label if "evidence_label" in body.model_fields_set else row["evidence_label"]
    useful = _useful(row, body, loaded.offered)
    if label is None:
        if body.useful_chunk_ids is not None:
            raise ApiError(422, "VALIDATION_FAILED", "useful_chunk_ids: evidence_label 과 함께 보내 주세요.", {"field": "useful_chunk_ids"})
        useful = None
    if (label, useful) == (row["evidence_label"], row["useful_chunk_ids"]):
        return {}
    marked = {"labeled_by": by, "labeled_at": loaded.at} if label else {"labeled_by": None, "labeled_at": None}
    return {"evidence_label": label, "useful_chunk_ids": useful, **marked}


def _useful(row: dict, body: FeedbackUpdateRequest, offered: Choices) -> list[str] | None:
    before = row["useful_chunk_ids"]
    if "useful_chunk_ids" not in body.model_fields_set:
        return before
    hidden = [chunk_id for chunk_id in before or () if chunk_id and chunk_id not in offered.open_ids]  # 다른 검수자가 고른, 이 사람이 못 여는 조각은 말없이 남김
    if body.useful_chunk_ids is None:
        return hidden or None
    if not body.useful_chunk_ids:
        return [NONE_OF_MINE, *hidden] if hidden or not offered.all_shown else []
    names = [c["chunk_id"] for c in offered.rows]
    if not set(body.useful_chunk_ids) <= set(names):  # 없는 번호와 못 여는 번호가 같은 답
        raise ApiError(422, "VALIDATION_FAILED", "useful_chunk_ids: 이 답변의 후보에 없는 조각입니다.", {"field": "useful_chunk_ids"})
    return [chunk_id for chunk_id in names if chunk_id in body.useful_chunk_ids] + hidden
