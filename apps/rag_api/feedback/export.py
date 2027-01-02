"""Golden QA 후보 내보내기(`api/feedback.md` 6절, 22차 2-1 · 2-2, 9경로 계획 B.2).

PG 에 붙은 정규 분기(`review_scope`)의 후보 표시 신고 중 인용이 모두 계보 확인 · 열람 가능이고 현행 문서 등급과 인용 판 등급이 모두 내보내기 등급
(설정 `feedback_policy.golden_export_levels`, 기본 C · D, A 는 규칙 ① 로 늘 뺌)인 것만,
표시한 순서로 낸다. 질문의 개인정보는 늘 가려서 낸다(DB 의 신고 글은 그대로, 설정 `questions` 와 상관없음). 문항 ID 는 `GQA-FB-{feedback_id}`(다시 표시해도 같음).
결과를 읽기 전에 같은 트랜잭션에서 이벤트 로그 `golden_export` 한 줄(내보내기 조건만, 결과 행 · 질문 · 답변 없음, 경계 계약 1.3)을 먼저 쓰고
커밋된 뒤에만 낸다(감사 조회 `audit_log_view` 꼴). DB 가 받지 않으면(증분 20261220_02 전이거나 감사 쓰기 권한 없음) 503 이라 감사 없이 내보내지 않음.
"""
from collections.abc import AsyncIterator, Collection
from datetime import date
from typing import BinaryIO

from rag_api.contracts.feedback_review import GoldenCase, GoldenExportQuery
from rag_api.feedback import review
from rag_api.feedback.detail import Caller
from rag_api.shared.csv_export import write_csv
from rag_api.shared.question_pii import hidden
from rag_shared import audit
from rag_shared.current_version import kst_date_range, kst_range_unconvertible
from rag_shared.errors import ApiError
from rag_shared.policy.protection import withheld
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.sql import Sql, render

EXPORT_SQL = """
SELECT f.feedback_id, f.created_at, f.feedback_type, f.dept_code, f.knowledge_pack, f.query_text, f.cited_chunk_ids, f.cited_version_ids
FROM answer_feedback f
WHERE {where} AND f.is_golden_candidate
ORDER BY f.golden_candidate_at, f.created_at, f.feedback_id
"""
CSV_HEADER = tuple(GoldenCase.model_fields)


def exportable(cited: list, levels: Collection[str]) -> bool:
    shared = {level for level in levels if not withheld(level)}  # A 는 규칙 ① 로 늘 뺌(설정 검증과 이중)
    return bool(cited) and all(judgment.state == "visible" and set() < set(judgment.levels) <= shared for *_, judgment in cited)  # 등급을 모르면(빈 값) 내보내지 않음


def golden_case(row, cited: list, pii: InputPiiPolicy) -> GoldenCase:
    return GoldenCase(
        id=f"GQA-FB-{row['feedback_id']}", actor_dept=row["dept_code"], pack=row["knowledge_pack"], query=hidden(row["query_text"], pii)[0],
        expected_doc_ids=list(dict.fromkeys(cited_row["doc_id"] for _, cited_row, _ in cited)),
        expected_behavior="answer_with_citation" if row["feedback_type"] == "like" else None,
        source_feedback_id=row["feedback_id"])


def _window(where: Sql, start: date | None, end: date | None) -> Sql:
    """검수 범위 `where` 에 후보 표시일 조건을 더함(기간 순서는 `golden_cases` 가 연결 전에 봄)."""
    if start:
        where += Sql(" AND f.golden_candidate_at >= $?", (kst_date_range(start, start)[0],))
    if end:
        where += Sql(" AND f.golden_candidate_at < $?", (kst_date_range(end, end)[1],))
    return where


async def golden_cases(pool, caller: Caller, query: GoldenExportQuery) -> list[GoldenCase]:
    """`caller` 의 내보내기 등급(요청에 고정한 설정), `query.start` · `query.end` 는 후보 표시일(한국 날짜, 양끝 포함, 둘 다 선택).
    범위는 역할 · 부서와 상관없이 전사(PG 에 붙은 정규 분기 전체, 계획 1.2 — 신고 검수 설정을 따르지 않음)."""
    period = (query.start, query.end)
    if (period[0] or date.min) > (period[1] or date.max):
        raise ApiError(422, "VALIDATION_FAILED", "to 는 from 과 같거나 뒤의 날짜여야 합니다.", {"field": "to"})
    for field, day in (("from", query.start), ("to", query.end)):  # 한쪽씩: `_window` 는 날마다 양끝을 다 계산함
        if kst_range_unconvertible(day, day):
            raise ApiError(422, "VALIDATION_FAILED", f"{field}: 내보낼 수 없는 날짜입니다.", {"field": field})
    ctx = caller.ctx
    at = review.now()
    detail = {"from": query.start and query.start.isoformat(), "to": query.end and query.end.isoformat(),
              "format": query.format, "levels": list(caller.policy.golden_export_levels), "trace_id": caller.trace_id}
    # shortcut: 보관 분기의 후보를 메모리에 한 번에 읽음, 후보가 수만 건이 되면 커서로 나눠 읽기
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
        await audit.record_new_action(conn, "golden_export", ctx.user_id, detail, caller.ip)
        sql, args = render(EXPORT_SQL, where=_window(await review.review_scope(conn, "all"), *period))
        rows = await conn.fetch(sql, *args)
        judged = await review.judge_citations(conn, caller.who, rows, at)
    cases = []
    for row in rows:
        cited = review.golden_evidence(review.cited_of(row, judged))
        if exportable(cited, caller.policy.golden_export_levels):
            cases.append(golden_case(row, cited, caller.pii_policy))
    return cases


async def _csv_rows(cases: list[GoldenCase]) -> AsyncIterator[list]:
    for case in cases:
        yield ["|".join(value) if isinstance(value, list) else value for value in case.model_dump(mode="json").values()]


async def write_cases(cases: list[GoldenCase]) -> BinaryIO:
    """CSV: 같은 키를 열로, 배열은 `|` 로 이음(api/feedback.md 6절)."""
    return await write_csv(CSV_HEADER, _csv_rows(cases), max_rows=len(cases))


def csv_filename(start: date | None, end: date | None) -> str:
    return f"golden_candidates_{start or 'all'}_{end or 'all'}.csv"
