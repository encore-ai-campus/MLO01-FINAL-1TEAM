"""신고 상세(`api/feedback.md` 4절, 9경로 계획 B.2): 목록 한 건 + 저장 답변 + 지금 검수자 열람으로 다시 읽은 근거.

없는 신고 · PG 에 붙은 정규 분기 밖(DEFAULT 파티션 행 포함) · 검수 범위(맡은 부서의 소관) 밖은 모두 같은 404. 못 보는 인용은 문서마다 `acl_denied`, 글을 보여 준 인용과
A급이 근거인 답변을 보여 준 때의 그 A급은 판마다 `doc_view`(둘 다 `via=feedback`)를 응답 경로 밖에서 씀(처리 PATCH 는 커밋 뒤). 계보를 확인하지 못한 인용은 감사하지 않음(거짓 기록 금지, audit.md 2절).
"""
import asyncio
import hashlib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.feedback_review import DeptHiddenEvidence, FeedbackDetailResponse, HiddenEvidence, VisibleEvidence
from rag_api.documents.service import Opened, locate
from rag_api.feedback import labels, review
from rag_api.knowledge_engine.acl import acl_predicate, active_packs
from rag_api.shared.access_audit import audit_later, denial_detail
from rag_shared.chunking import Chunk, archive_json
from rag_shared.current_version import KST
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import Reader, read_level
from rag_shared.policy.protection import Gate, withheld
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.sql import Sql, render
from rag_shared.version_header import body_of, header_or_empty

# 같은 UUID 가 다른 분기에 또 있으면 최근 것(전역 유일은 발급 쪽이 보장, 22차 2-2)
# answer_trace_id: 칸이 없는 DB(증분 20261226_04 전)에서도 NULL 로 읽힘
DETAIL_SQL = """
SELECT to_jsonb(f) ->> 'trace_id' AS answer_trace_id, f.feedback_id, f.created_at, f.feedback_type, f.review_status, f.dept_code, f.query_text, f.comment,
       f.answer_snapshot, f.cited_chunk_ids, f.cited_version_ids, f.resolved_by, f.resolved_at, f.resolution_note,
       f.is_golden_candidate, f.golden_candidate_at, f.evidence_label, f.useful_chunk_ids, f.labeled_by, f.labeled_at, u.user_id AS reporter_id, u.name AS reporter_name
FROM answer_feedback f LEFT JOIN user_account u ON u.user_id = f.user_id
WHERE {where} AND f.feedback_id = {feedback_id}
ORDER BY f.created_at DESC
LIMIT 1{lock}
"""

# 볼 수 있는 인용의 조각 본문(현행 조각 → 지난 판 조각)과 그 판 원문. 03시 정리로 둘 다 없으면 content 가 NULL 이고 `_cut_again` 이 원문에서 찾음(13차 85줄).
# `{where}` 는 acl_predicate(판정과 같은 문서 문: 현행 + 활성 팩 + 열람), 지난 판 머리말은 판정에서 이미 봄
BODIES_SQL = """
SELECT cited.chunk_id, lv.version_id, lv.doc_id, lv.doc_version, lv.raw_markdown, lv.chunk_archive_sha256,
       coalesce(c.section_path, ch.section_path) AS section_path, coalesce(c.content, ch.content) AS content
FROM unnest({chunk_ids}::text[], {version_ids}::uuid[]) AS cited(chunk_id, version_id)
JOIN document_version lv ON lv.version_id = cited.version_id
JOIN document d ON d.doc_id = lv.doc_id
JOIN document_version v ON v.version_id = d.current_version_id
LEFT JOIN chunk c ON c.version_id = lv.version_id AND c.chunk_id = cited.chunk_id
LEFT JOIN chunk_history ch ON ch.version_id = lv.version_id AND ch.chunk_id = cited.chunk_id
WHERE {where}
"""


@dataclass(frozen=True)
class Caller:
    """요청 묶음: 요청자 · 부서 이름표 · 추적 ID · 접속 IP · 신고를 맡는 부서(`policy.features`) · 신고 처리 정책 · 막을 입력 개인정보 종류 · 못 보는 인용이 이 등급이면 답변도 가림(`document_view_permissions`)."""
    who: Reader
    departments: Mapping[str, str]
    trace_id: str
    ip: str | None
    depts: Literal["all"] | tuple[str, ...]
    policy: FeedbackPolicy
    pii_policy: InputPiiPolicy
    hide_levels: tuple[str, ...]
    split: Callable[[Mapping], dict[str, Chunk]]  # 판(`BODIES_SQL` 행) → 지금 규칙으로 쪼갠 조각

    @property
    def ctx(self) -> AuthContext:
        return self.who.ctx


@dataclass
class Loaded:
    row: dict
    cited: list  # (chunk_id, 판 행 또는 None, Judgment), 저장 순서. 번호 없는 근거는 chunk_id 가 None
    bodies: dict  # chunk_id → BODIES_SQL 행(볼 수 있는 인용만)
    offered: labels.Choices = labels.Choices()  # 표시할 수 있는 후보
    at: datetime | None = None  # 읽은 시각(현행 판 판정 · 처리 시각이 같은 값을 씀)

    def text_of(self, chunk_id: str | None):
        """보여 줄 글이 있는 조각의 행. 볼 수 없거나, 정리돼 글을 못 찾은 조각은 None."""
        body = self.bodies.get(chunk_id)
        return body if body is not None and body["content"] is not None else None

    def answer(self, hide_levels: Collection[str]) -> str | None:
        """이 사람에게 보여 줄 저장 답변. 가리는 인용이 하나라도 있으면 None."""
        return None if any(judgment.hides_answer(hide_levels) for *_, judgment in self.cited) else self.row["answer_snapshot"]

    def can_finish(self, hide_levels: Collection[str]) -> bool:
        """볼 권한이 없어 답변이 가려진 인용이 없는지. 누구도 확인할 수 없어서만 가려진 신고는 끝낼 수 있음: 안 그러면 영영 남음."""
        return not any(judgment.lacks_right(hide_levels) for *_, judgment in self.cited)


async def load(conn, feedback_id: UUID, caller: Caller, *, lock: bool = False) -> Loaded:
    ctx = caller.ctx
    at = review.now()
    sql, args = render(DETAIL_SQL, where=await review.review_scope(conn, caller.depts), feedback_id=feedback_id,
                       lock=Sql(" FOR UPDATE OF f" if lock else ""))
    row = await conn.fetchrow(sql, *args)
    if row is None:
        raise ApiError(404, "NOT_FOUND", "신고를 찾을 수 없습니다.")
    cited = review.cited_of(row, await review.judge_citations(conn, caller.who, [row], at))
    visible = [(chunk_id, cited_row["cited_version_id"]) for chunk_id, cited_row, judgment in cited if chunk_id is not None and judgment.state == "visible"]
    bodies = {}
    if visible:
        where = acl_predicate(caller.who, active_packs(ctx, True), at.astimezone(KST).date(), gate=Gate.READ)
        sql, args = render(BODIES_SQL, where=where, chunk_ids=[chunk_id for chunk_id, _ in visible],
                           version_ids=[version_id for _, version_id in visible])
        bodies = {body["chunk_id"]: body for body in await conn.fetch(sql, *args)}
        gone = [dict(body) for body in bodies.values() if body["content"] is None]
        if gone:
            bodies |= await asyncio.to_thread(_cut_again, gone, caller.split)
    offered = await labels.choices(conn, caller.who, row["answer_trace_id"], row["useful_chunk_ids"])
    return Loaded(dict(row), cited, bodies, offered, at)


def _archive_sha256(version: Mapping, cut: Mapping[str, Chunk]) -> str:
    rows = [{"chunk_id": c.chunk_id, "chunk_index": i, "section_path": c.section_path, "content": c.content} for i, c in enumerate(cut.values(), 1)]
    return hashlib.sha256(archive_json(version["version_id"], version["doc_id"], version["doc_version"], rows)).hexdigest()


def _cut_again(gone: list[dict], split: Callable[[Mapping], dict[str, Chunk]]) -> dict[str, dict]:
    """정리된 조각을 판 원문에서 다시 쪼개 번호로 찾음. 볼 수 있다고 이미 판정한 인용만 받음. 게시 때의 조각과 다르면(보관본의 SHA-256) 찾지 못한 것."""
    chunks: dict[str, Chunk] = {}
    for version in {body["version_id"]: body for body in gone}.values():
        cut = split(version)
        if _archive_sha256(version, cut) == version["chunk_archive_sha256"]:
            chunks |= cut
    return {body["chunk_id"]: {**body, "section_path": found.section_path, "content": found.content}
            for body in gone if (found := chunks.get(body["chunk_id"]))}


def _evidence(cite: tuple, body, departments: Mapping[str, str]):
    chunk_id, row, judgment = cite
    if judgment.state == "visible":
        return VisibleEvidence(chunk_id=chunk_id, doc_id=row["doc_id"], doc_version=row["doc_version"],
                               is_current=row["is_current"], section_path=body["section_path"] if body else None,
                               text=locate(body_of(body["raw_markdown"]), body["content"]) if body else None)
    if judgment.shows_dept:
        owner = row["dept_owner"]
        return DeptHiddenEvidence(chunk_id=chunk_id, dept_owner=owner, dept_name=departments.get(owner, owner))
    return HiddenEvidence(chunk_id=chunk_id)


def detail_fields(loaded: Loaded, departments: Mapping[str, str], hide_levels: Collection[str]) -> dict:
    fields = review.item_fields(loaded.row, loaded.cited)
    fields["answer"] = loaded.answer(hide_levels)
    fields["can_finish"] = loaded.can_finish(hide_levels)
    fields["answer_trace_id"] = loaded.row["answer_trace_id"]
    fields |= {"evidence_label": loaded.row["evidence_label"], "useful_chunk_ids": loaded.offered.shown(loaded.row["useful_chunk_ids"]),
               "labeled_by": loaded.row["labeled_by"], "labeled_at": review.kst(loaded.row["labeled_at"]), "candidates": loaded.offered.rows}
    fields["evidence"] = [_evidence(cite, loaded.text_of(cite[0]), departments) for cite in loaded.cited if cite[0] is not None]
    return fields


def audit_reading(pool, loaded: Loaded, caller: Caller) -> None:
    """상세와 처리의 응답을 받은 것의 기록. 둘 다 같은 근거의 글을 줌."""
    _audit_denials(pool, loaded, caller)
    _audit_views(pool, loaded, caller)


def _audit_views(pool, loaded: Loaded, caller: Caller) -> None:
    """글을 보여 준 판마다 `doc_view` 한 줄. 한 문서의 두 판은 두 줄, 한 판의 여러 조각은 한 줄. A급이 근거인 답변을 보여 준 때는 근거의 글이 안 나갔어도
    (내린 문서 · 정리된 조각 · 신고에서 빠진 근거) 그 판의 줄을 남김: A급으로 쓴 글을 읽은 일."""
    answered = loaded.answer(caller.hide_levels) is not None
    read = {}
    for chunk_id, row, _ in loaded.cited:
        if row is None:
            continue
        level = row["security_level"] if row["is_current"] else read_level(header_or_empty(row["head"]), row["security_level"])
        wrote_from_a = answered and any(map(withheld, (row["security_level"], level)))
        if loaded.text_of(chunk_id) or wrote_from_a:
            read[row["cited_version_id"]] = (row, level)
    for version_id, (row, level) in read.items():
        opened = Opened(row["doc_id"], row["dept_owner"], version_id, row["doc_version"], level, "feedback")
        audit_later(pool, caller.trace_id, caller.ctx.user_id, opened.detail(caller.ctx, caller.trace_id, feedback_id=str(loaded.row["feedback_id"])), caller.ip, action="doc_view")


def _audit_denials(pool, loaded: Loaded, caller: Caller) -> None:
    """못 보는 인용의 문서마다 `acl_denied` 한 줄(그 문서의 첫 인용 기준, 지난 판이면 그 판)."""
    first = {}
    for _, row, judgment in loaded.cited:
        if judgment.state == "denied":
            first.setdefault(row["doc_id"], (judgment.reason, None if row["is_current"] else row["doc_version"]))
    for doc_id, (reason, doc_version) in first.items():
        detail = denial_detail(caller.ctx, doc_id, "feedback", reason, caller.trace_id, doc_version)
        audit_later(pool, caller.trace_id, caller.ctx.user_id, detail, caller.ip)


async def get_feedback(pool, feedback_id: UUID, caller: Caller) -> FeedbackDetailResponse:
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        loaded = await load(conn, feedback_id, caller)
    audit_reading(pool, loaded, caller)
    return FeedbackDetailResponse(**detail_fields(loaded, caller.departments, caller.hide_levels), trace_id=caller.trace_id)
