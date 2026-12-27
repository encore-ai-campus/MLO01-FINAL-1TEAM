"""신고 검수 큐와 그 페이지에 표시할 인용 메타데이터를 읽음. 인용 판정(`judge`)은 상세 · 처리 · 후보 내보내기도 같이 씀."""
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from rag_api.contracts.feedback_review import (
    DEFAULT_TYPES, ReviewCitation, ReviewListItem, ReviewListQuery, ReviewListResponse, ReviewReporter, review_cursor,
)
from rag_api.documents.service import CHUNK_ID, HEAD_CHARS
from rag_api.knowledge_engine.acl import active_packs, visible_predicate
from rag_shared.audit import partition_ranges
from rag_shared.current_version import KST, current_predicate
from rag_shared.policy.document_view import Reader, Viewer, can_view_version, readable_depts, version_level
from rag_shared.policy.protection import GRADE_A, Gate, denial_reason, department_only, derivable, withheld
from rag_shared.source_check import DEPT_LEVELS
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header

if TYPE_CHECKING:  # `detail` 이 이 파일을 부름
    from rag_api.feedback.detail import Caller

# 검수 범위의 소관 판정: 신고가 번호로 적은 인용의 문서. 옮겨 온 두 배열은 순서와 길이가 따로일 수 있어 자리가 아니라 (문서, 판 이름)으로 맞춤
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
       f.cited_chunk_ids, f.cited_version_ids, f.resolved_by, f.resolved_at, f.resolution_note, f.is_golden_candidate, f.golden_candidate_at,
       u.user_id AS reporter_id, u.name AS reporter_name
FROM answer_feedback f LEFT JOIN user_account u ON u.user_id = f.user_id
WHERE {where}
ORDER BY {ordering}
LIMIT {fetch_size}
"""

# 신고가 적은 판마다 한 행. 나오지 않는 판(활성 팩 · 판 상태 밖)은 계보를 확인하지 못한 것(`unverified`). 현행이 없는 문서(급히 내림 · 기간이 끝남)는
# `has_current` 가 거짓인 행으로 나와, 등급에 A 가 있는지와 볼 권한이 있는지만 보고 역시 `unverified`. 외부 참고 사례는 사내 근거로 확인하지
# 않으므로(24차 4절) 현행이 있어도 같은 길로 감
CITATIONS_SQL = """
SELECT f.feedback_id, f.created_at, d.doc_id, d.title, d.dept_owner, d.security_level,
       lv.version_id AS cited_version_id, lv.doc_version,
       lv.version_id IS NOT DISTINCT FROM d.current_version_id AS is_current, ({visible}) AS document_allowed, now_current.yes AS has_current,
       d.doc_type = 'benchmark_reference' AS is_reference,
       CASE WHEN lv.version_id IS DISTINCT FROM d.current_version_id OR NOT now_current.yes THEN left(lv.raw_markdown, {head_chars}) END AS head
FROM answer_feedback f
JOIN unnest({feedback_ids}::uuid[], {created_ats}::timestamptz[]) AS page(feedback_id, created_at)
  ON f.feedback_id = page.feedback_id AND f.created_at = page.created_at
JOIN document_version lv ON lv.version_id = ANY(f.cited_version_ids)
JOIN document d ON d.doc_id = lv.doc_id
LEFT JOIN document_version v ON v.version_id = d.current_version_id AND v.doc_id = d.doc_id
CROSS JOIN LATERAL (SELECT coalesce({current}, FALSE) AND d.doc_type <> 'benchmark_reference' AS yes) AS now_current
WHERE d.knowledge_pack = ANY({packs}::text[])
  AND lv.version_status IN ('active', 'archived')
"""


@dataclass(frozen=True)
class Judgment:
    """인용 하나의 판정(9경로 계획 B.1). `levels` = (현행 문서 등급, 인용 판 등급), 머리말 손상 · 계보 미확인은 빈 값(볼 수 있어도).
    `reason` 은 `denied` 의 `acl_denied` 사유(`grade_a_denied` · `dept_forbidden` · `header_unreadable`)."""
    state: Literal["visible", "denied", "unverified"]
    levels: tuple[str, ...] = ()
    reason: str | None = None
    unseen: tuple[str, ...] = ()  # 누구도 확인할 수 없는 인용인데 볼 권한도 함께 없는 문서 · 판의 등급(`levels` 는 이때 비어 있음)
    whole: bool = False  # 확인하지 못하지만 그 까닭만으로는 가리지 않음: 문서의 지금 등급과 인용한 판의 등급이 모두 A 가 아니거나 외부 참고 사례

    def lacks_right(self, hide_levels: Collection[str]) -> bool:
        """볼 권한이 없어서 저장 답변을 가리는지: 못 보는 A급은 늘(22차 1-2), 그 밖은 회사가 고른 등급(`document_view_permissions.hide_answers_citing_levels`)에 들 때."""
        beyond = self.levels if self.state == "denied" else ()
        return any(withheld(level) or level in hide_levels for level in (*beyond, *self.unseen))

    @property
    def unknown(self) -> bool:
        """누구도 확인할 수 없어서 저장 답변을 가리는지: 계보 미확인 · 머리말 손상(계획 B.2 `answer`). 급히 내렸거나 기간이 끝난 문서는 A급이 아니면 그 까닭으로 가리지 않음(22차 1-2 는 A급만 말함)."""
        return not self.whole if self.state == "unverified" else self.reason == "header_unreadable"

    def hides_answer(self, hide_levels: Collection[str]) -> bool:
        """저장 답변을 가리는 인용."""
        return self.unknown or self.lacks_right(hide_levels)

    @property
    def shows_dept(self) -> bool:
        """못 보는 B급(A급 없음)만 소관 부서를 보임(19차 2절 2)."""
        return self.reason == "dept_forbidden" and any(level in DEPT_LEVELS for level in self.levels)  # 거부 사유가 A 를 이미 뺌

    @property
    def for_everyone(self) -> bool:
        """전 직원이 읽는 문서(C · D급)로 확인됐는지. 등급을 모르면 아님."""
        return bool(self.levels) and not any(map(department_only, self.levels))


UNVERIFIED = Judgment("unverified")


def now() -> datetime:
    return datetime.now(UTC)


async def review_scope(conn, depts: Literal["all"] | tuple[str, ...]) -> Sql:
    """검수 범위: 지금 붙어 있는 정규 파티션(`audit.partition_ranges`) 각각의 `[하한, 상한)` 안의 신고만. 가운데 빈 분기 ·
    마지막 상한 뒤에 DEFAULT 로 들어간 행은 빠짐(앱은 "최근 몇 분기" 숫자를 갖지 않음, 정책 설정화 계획 1.4). 정규 파티션이 없으면
    빈 범위. `depts` 는 이 사람이 신고를 맡는 부서(`policy.features`), `all` 이 아니면 그 부서들의 소관 문서를 인용한 신고로 좁힘."""
    where = Sql("FALSE")
    for lo, hi in await partition_ranges(conn, "answer_feedback"):
        where += Sql(" OR (f.created_at >= $? AND f.created_at < $?)", (lo, hi))
    where = Sql("(") + where + Sql(")")
    if depts != "all":
        where += Sql(" AND EXISTS (SELECT 1 FROM ") + LINEAGE + Sql(" WHERE d.dept_owner = ANY($?::text[]))", (list(depts),))
    return where


def _page_query(filters: ReviewListQuery, scope: Sql, hide_levels: Collection[str] = ()):
    """`scope` 는 `review_scope` 가 만든 검수 범위 조건, `hide_levels` 는 못 보는 인용이 답변을 가리는 등급(A급 밖)."""
    where = scope + Sql(" AND f.review_status = ANY($?::text[])", (filters.status.split(","),))
    types = filters.type or (None if filters.golden else DEFAULT_TYPES)
    if types is not None:
        where += Sql(" AND f.feedback_type = ANY($?::text[])", (types.split(","),))
    if filters.golden:
        where += Sql(" AND f.is_golden_candidate")
    if filters.restricted:
        where += Sql(" AND ") + restricted_sql(hide_levels)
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
    if not row["has_current"]:
        return _without_current(row, v)
    if not row["is_current"]:
        grade = _archived_grade(row["head"], v, document_level)
        if grade is None and v.everything:
            return Judgment("visible")  # 등급을 몰라 Golden QA 의 근거로는 여전히 못 씀
        if grade is None:
            return Judgment("denied", reason="header_unreadable", unseen=() if row["document_allowed"] else (document_level,))
        target_level, target_allowed = grade
    levels = (document_level, target_level)
    if row["document_allowed"] and target_allowed:
        return Judgment("visible", levels)
    return Judgment("denied", levels, denial_reason(*levels))


def _without_current(row, v: Viewer) -> Judgment:
    """현행이 없는 문서나 외부 참고 사례의 인용. 근거로는 확인하지 못한 것이고, 답변을 가릴지만 등급으로 정함."""
    document_level = row["security_level"]
    unseen = () if row["document_allowed"] else (document_level,)
    grade = _archived_grade(row["head"], v, document_level)
    if grade is None:
        return Judgment("unverified", unseen=unseen)
    level, allowed = grade
    if not (row["is_current"] or allowed):
        unseen += (level,)
    return Judgment("unverified", unseen=unseen, whole=row["is_reference"] or (derivable(document_level) and derivable(level)))


# 신고가 적은 판(번호 없이 판만 적힌 근거도)이 가려질 수 있는 등급의 문서이거나 지난 판
RESTRICTED_SQL = """EXISTS (SELECT 1 FROM document_version lv JOIN document d ON d.doc_id = lv.doc_id
WHERE lv.version_id = ANY(f.cited_version_ids) AND (d.security_level = ANY($?::text[]) OR lv.version_id IS DISTINCT FROM d.current_version_id))"""


def restricted_sql(hide_levels: Collection[str]) -> Sql:
    """볼 권한이 없어 답변이 가려진 사람이 있을 수 있는 신고(`f`). 지난 판의 등급은 머리말에 있어 SQL 로 고르지 못하므로 넉넉히 넣음(보통 검수자도 끝낼 수 있는
    신고가 섞임)."""
    return Sql(RESTRICTED_SQL, ([GRADE_A, *hide_levels],))


def citation(chunk_id: str, row, judgment: Judgment) -> ReviewCitation:
    if judgment.state == "visible":
        return ReviewCitation(chunk_id=chunk_id, doc_id=row["doc_id"], title=row["title"], dept_owner=row["dept_owner"])
    return ReviewCitation(chunk_id=chunk_id, dept_owner=row["dept_owner"] if judgment.shows_dept else None)


async def judge_citations(conn, who: Reader, rows, at: datetime) -> dict:
    """신고 행들이 적은 판을 이 사람의 권한으로 판정: (created_at, feedback_id) → {판 번호: (판 행, Judgment)}. 계보를 확인 못 한 판은 빠짐."""
    if not any(row["cited_chunk_ids"] for row in rows):
        return {}
    packs = active_packs(who.ctx, True)  # 원문 보기와 같은 팩: 외부 참고 사례도 엶
    sql, args = render(CITATIONS_SQL, packs=packs, visible=visible_predicate(who, packs, gate=Gate.READ),
                       current=current_predicate(at.astimezone(KST).date()), head_chars=HEAD_CHARS,
                       feedback_ids=[row["feedback_id"] for row in rows], created_ats=[row["created_at"] for row in rows])
    judged = defaultdict(dict)
    for row in await conn.fetch(sql, *args):
        judged[row["created_at"], row["feedback_id"]][row["cited_version_id"]] = (row, judge(row, who.view))
    return judged


def _left_out(chunk_ids: list, numbered: list, versions: list) -> list:
    """칸마다, 번호 없이 판만 적힌 근거(답변에 보였는데 신고에서 빠진 것, `service.submit`)의 판. 아니거나 모르면 None.
    옮겨 온 행의 두 배열은 순서와 길이가 따로라 자리로 짝지을 수 없음: 번호를 아는 칸이 모두 제 판과 나란하고 그 판이 다른 칸에 없을 때만 믿음."""
    if len(chunk_ids) != len(versions) or any(mine not in (None, version) for mine, version in zip(numbered, versions, strict=True)):
        return [None] * len(chunk_ids)
    return [version if chunk_id is None and versions.count(version) == 1 else None for chunk_id, version in zip(chunk_ids, versions, strict=True)]


def cited_of(row, judged: dict) -> list[tuple[str | None, object, Judgment]]:
    """신고 한 건의 인용을 저장 순서대로 (chunk_id, 판 행 또는 None, Judgment). 번호 없는 근거도 판을 알면 같은 판정으로, 모르면 확인하지 못한 인용
    (`UNVERIFIED`)으로 남김(답변 가림 · 감사 · 후보 거절이 보도록). 번호 글이 없는 항목은 응답을 만드는 자리에서만 뺌."""
    found = judged.get((row["created_at"], row["feedback_id"]), {})
    by_name = {(version["doc_id"], version["doc_version"]): version_id for version_id, (version, _) in found.items()}
    chunk_ids = row["cited_chunk_ids"]
    numbered = [(match := CHUNK_ID.fullmatch(chunk_id or "")) and by_name.get(match.groups()) for chunk_id in chunk_ids]
    left_out = _left_out(chunk_ids, numbered, row["cited_version_ids"])
    return [(chunk_id, *found.get(mine or unnumbered, (None, UNVERIFIED))) for chunk_id, mine, unnumbered in zip(chunk_ids, numbered, left_out, strict=True)]


def golden_evidence(cited: list) -> list:
    """Golden QA 후보를 정할 때 볼 인용. 빠진 근거는 기대 근거가 아님: 전 직원이 읽는 문서(C · D급)면 세지 않고, 부서 문서(A · B급)거나
    확인하지 못한 것이면 볼 수 있는 사람에게도 근거를 확인할 수 없는 신고(22차 65줄)."""
    held_back = [(None, None, UNVERIFIED) for chunk_id, _, judgment in cited if chunk_id is None and not judgment.for_everyone]
    return [cite for cite in cited if cite[0] is not None] + held_back


def kst(value: datetime | None) -> datetime | None:
    return value.astimezone(KST) if value else None


def item_fields(row, cited: list) -> dict:
    """목록 한 건(`ReviewListItem`)의 필드. 상세 · 처리 응답도 같은 필드에서 시작."""
    return dict(
        feedback_id=row["feedback_id"], created_at=row["created_at"].astimezone(KST),
        feedback_type=row["feedback_type"], review_status=row["review_status"],
        reporter=ReviewReporter(user_id=row["reporter_id"], name=row["reporter_name"], dept_code=row["dept_code"]),
        question=row["query_text"], comment=row["comment"],
        cited=[citation(chunk_id, cited_row, judgment) for chunk_id, cited_row, judgment in cited if chunk_id is not None],
        resolved_by=row["resolved_by"], resolved_at=kst(row["resolved_at"]),
        resolution_note=row["resolution_note"], is_golden_candidate=row["is_golden_candidate"],
        golden_candidate_at=kst(row["golden_candidate_at"]),
    )


async def list_feedback(pool, filters: ReviewListQuery, caller: "Caller") -> ReviewListResponse:
    at = now()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = _page_query(filters, await review_scope(conn, caller.depts), caller.hide_levels)
        rows = await conn.fetch(sql, *args)
        page = rows[:filters.limit]
        judged = await judge_citations(conn, caller.who, page, at)

    feedback = [ReviewListItem(**item_fields(row, cited_of(row, judged))) for row in page]
    next_cursor = review_cursor(filters.sort, page[-1]["created_at"], page[-1]["feedback_id"]) if len(rows) > len(page) else None
    return ReviewListResponse(feedback=feedback, next_cursor=next_cursor, trace_id=caller.trace_id)
