"""신고 검수 큐와 그 페이지에 표시할 인용 메타데이터를 읽음. 인용 판정(`judge`)은 상세 · 처리 · 후보 내보내기도 같이 씀."""
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from rag_api.auth.context import AuthContext
from rag_api.contracts.feedback_review import (
    DEFAULT_TYPES, ReviewCitation, ReviewListItem, ReviewListQuery, ReviewListResponse, ReviewReporter, review_cursor,
)
from rag_api.documents.service import CHUNK_ID, HEAD_CHARS
from rag_api.knowledge_engine.acl import active_packs, visible_predicate
from rag_shared.audit import partition_ranges
from rag_shared.current_version import KST, current_predicate
from rag_shared.policy.document_view import Reader, Viewer, can_view_version, readable_depts, version_level
from rag_shared.policy.protection import Gate, denial_reason
from rag_shared.source_check import DEPT_LEVELS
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

# 행이 나오지 않는 인용(모양 · 판 불일치, 활성 팩 · 현행 · 판 상태 밖)은 계보를 확인하지 못한 것(`unverified`)
CITATIONS_SQL = """
SELECT f.feedback_id, f.created_at, ids.chunk_id, d.doc_id, d.title, d.dept_owner, d.security_level,
       lv.version_id AS cited_version_id, lv.doc_version,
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


@dataclass(frozen=True)
class Judgment:
    """인용 하나의 판정(9경로 계획 B.1). `levels` = (현행 문서 등급, 인용 판 등급), 머리말 손상 · 계보 미확인은 빈 값.
    `reason` 은 `denied` 의 `acl_denied` 사유(`grade_a_denied` · `dept_forbidden` · `header_unreadable`)."""
    state: Literal["visible", "denied", "unverified"]
    levels: tuple[str, ...] = ()
    reason: str | None = None

    def hides_answer(self, hide_levels: Collection[str]) -> bool:
        """저장 답변을 가리는 인용: 못 보는 A급 · 머리말 손상 · 계보 미확인(22차 1-2, 계획 B.2 `answer`)은 늘, 그 밖의 못 보는 인용은 문서의 지금 등급이나
        인용한 판의 등급이 회사가 고른 등급(`document_view_permissions.hide_answers_citing_levels`)에 들 때."""
        if self.state == "unverified" or self.reason in ("grade_a_denied", "header_unreadable"):
            return True
        return self.state == "denied" and not set(self.levels).isdisjoint(hide_levels)

    @property
    def shows_dept(self) -> bool:
        """못 보는 B급(A급 없음)만 소관 부서를 보임(19차 2절 2)."""
        return self.reason == "dept_forbidden" and any(level in DEPT_LEVELS for level in self.levels)  # 거부 사유가 A 를 이미 뺌


UNVERIFIED = Judgment("unverified")


def now() -> datetime:
    return datetime.now(UTC)


async def review_scope(conn, ctx: AuthContext, scope: str | None) -> Sql:
    """검수 범위: 지금 붙어 있는 정규 파티션(`audit.partition_ranges`) 각각의 `[하한, 상한)` 안의 신고만. 가운데 빈 분기 ·
    마지막 상한 뒤에 DEFAULT 로 들어간 행은 빠짐(앱은 "최근 몇 분기" 숫자를 갖지 않음, 정책 설정화 계획 1.4). 정규 파티션이 없으면
    빈 범위. `scope` 는 설정 `admin_features.feedback_review` 의 그 역할 범위, `all` 이 아니면 모두 주 부서의 소관 문서를 인용한
    신고로 좁힘(닫힘)."""
    where = Sql("FALSE")
    for lo, hi in await partition_ranges(conn, "answer_feedback"):
        where += Sql(" OR (f.created_at >= $? AND f.created_at < $?)", (lo, hi))
    where = Sql("(") + where + Sql(")")
    if scope != "all":
        where += Sql(" AND EXISTS (SELECT 1 FROM ") + LINEAGE + Sql(" WHERE d.dept_owner = $?)", (ctx.dept_code,))
    return where


def _page_query(filters: ReviewListQuery, scope: Sql):
    """`scope` 는 `review_scope` 가 만든 검수 범위 조건."""
    where = scope + Sql(" AND f.review_status = ANY($?::text[])", (filters.status.split(","),))
    types = filters.type or (None if filters.golden else DEFAULT_TYPES)
    if types is not None:
        where += Sql(" AND f.feedback_type = ANY($?::text[])", (types.split(","),))
    if filters.golden:
        where += Sql(" AND f.is_golden_candidate")
    if filters.sort == "newest":
        compare, ordering = "<", "f.created_at DESC, f.feedback_id DESC"
    else:
        compare, ordering = ">", "f.created_at ASC, f.feedback_id ASC"
    if key := filters.cursor_key():
        where += Sql(f" AND (f.created_at, f.feedback_id) {compare} ($?, $?)", key)
    return render(PAGE_SQL, where=where, ordering=Sql(ordering), fetch_size=filters.limit + 1)


def _archived_grade(head: str, v: Viewer, document_level: str) -> tuple[str, bool] | None:
    """지난 판 머리말의 (등급, 열람 가능). 머리말이 없거나 읽을 수 없거나 `allowed_depts` 가 글 목록이 아니면 None."""
    try:
        meta, _ = split_header(head)
        if not (readable_depts(meta) and meta["allowed_depts"]):
            return None
        return version_level(meta, document_level), can_view_version(v, meta, document_level)
    except (ValueError, RecursionError):
        return None


def judge(row, v: Viewer) -> Judgment:
    """`CITATIONS_SQL` 한 행(계보 확인된 인용)을 요청자 기준으로 판정."""
    document_level = target_level = row["security_level"]
    target_allowed = True
    if not row["is_current"]:
        grade = _archived_grade(row["head"], v, document_level)
        if grade is None:
            return Judgment("denied", reason="header_unreadable")
        target_level, target_allowed = grade
    levels = (document_level, target_level)
    if row["document_allowed"] and target_allowed:
        return Judgment("visible", levels)
    return Judgment("denied", levels, denial_reason(*levels))


def citation(chunk_id: str, row, judgment: Judgment) -> ReviewCitation:
    if judgment.state == "visible":
        return ReviewCitation(chunk_id=chunk_id, doc_id=row["doc_id"], title=row["title"], dept_owner=row["dept_owner"])
    return ReviewCitation(chunk_id=chunk_id, dept_owner=row["dept_owner"] if judgment.shows_dept else None)


async def judge_citations(conn, who: Reader, rows, at: datetime) -> dict:
    """신고 행들의 인용을 판정: (created_at, feedback_id, chunk_id) → (인용 행, Judgment). 계보를 확인 못 한 인용은 빠짐."""
    if not any(row["cited_chunk_ids"] for row in rows):
        return {}
    packs = active_packs(who.ctx, False)
    sql, args = render(CITATIONS_SQL, lineage=LINEAGE, packs=packs, visible=visible_predicate(who, packs, gate=Gate.READ),
                       current=current_predicate(at.astimezone(KST).date()), head_chars=HEAD_CHARS,
                       feedback_ids=[row["feedback_id"] for row in rows], created_ats=[row["created_at"] for row in rows])
    return {(row["created_at"], row["feedback_id"], row["chunk_id"]): (row, judge(row, who.view))
            for row in await conn.fetch(sql, *args)}


def cited_of(row, judged: dict) -> list[tuple[str | None, object, Judgment]]:
    """신고 한 건의 인용을 저장 순서대로 (chunk_id, 인용 행 또는 None, Judgment). 배열의 NULL 원소도 확인하지 못한 인용(`UNVERIFIED`)으로
    남김(답변 가림 · 후보 거절 · 내보내기 제외가 보도록). 번호 글이 없는 항목은 응답을 만드는 자리에서만 뺌."""
    return [(chunk_id, *judged.get((row["created_at"], row["feedback_id"], chunk_id), (None, UNVERIFIED)))
            for chunk_id in row["cited_chunk_ids"]]


def _kst(value: datetime | None) -> datetime | None:
    return value.astimezone(KST) if value else None


def item_fields(row, cited: list) -> dict:
    """목록 한 건(`ReviewListItem`)의 필드. 상세 · 처리 응답도 같은 필드에서 시작."""
    return dict(
        feedback_id=row["feedback_id"], created_at=row["created_at"].astimezone(KST),
        feedback_type=row["feedback_type"], review_status=row["review_status"],
        reporter=ReviewReporter(user_id=row["reporter_id"], name=row["reporter_name"], dept_code=row["dept_code"]),
        question=row["query_text"], comment=row["comment"],
        cited=[citation(chunk_id, cited_row, judgment) for chunk_id, cited_row, judgment in cited if chunk_id is not None],
        resolved_by=row["resolved_by"], resolved_at=_kst(row["resolved_at"]),
        resolution_note=row["resolution_note"], is_golden_candidate=row["is_golden_candidate"],
        golden_candidate_at=_kst(row["golden_candidate_at"]),
    )


async def list_feedback(pool, filters: ReviewListQuery, who: Reader, trace_id: str, scope: str | None) -> ReviewListResponse:
    at = now()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = _page_query(filters, await review_scope(conn, who.ctx, scope))
        rows = await conn.fetch(sql, *args)
        page = rows[:filters.limit]
        judged = await judge_citations(conn, who, page, at)

    feedback = [ReviewListItem(**item_fields(row, cited_of(row, judged))) for row in page]
    next_cursor = review_cursor(filters.sort, page[-1]["created_at"], page[-1]["feedback_id"]) if len(rows) > len(page) else None
    return ReviewListResponse(feedback=feedback, next_cursor=next_cursor, trace_id=trace_id)
