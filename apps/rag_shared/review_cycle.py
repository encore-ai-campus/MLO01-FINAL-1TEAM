"""현행 문서의 점검 기한(경계 계약 4.11). APP 의 `unverified` 배지와 분기 점검 작업(`quarterly_overdue`)이 같은 계산을 씀."""
import calendar
from collections.abc import Mapping
from datetime import date
from typing import Any

from rag_shared.current_version import KST
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.version_header import header_or_empty


def add_months(d: date, months: int) -> date:
    """달력 개월 더하기. 달 끝은 그달 마지막 날로 맞춤(2026-08-31 + 6 = 2027-02-28)."""
    year, month = divmod(d.month - 1 + months, 12)
    year, month = d.year + year, month + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _interval_months(cycle: DocumentReviewCycle, doc_type: str, chapter) -> int:
    """규칙은 위에서부터 처음 맞는 것, 없으면 기본 주기."""
    for rule in cycle.rules:
        in_chapter = chapter in rule.chapters if rule.chapters else True
        if doc_type in rule.doc_types and in_chapter:
            return rule.months
    return cycle.default_months


def reviewed_before(cycle: DocumentReviewCycle, day: date) -> date:
    """기준 날짜가 이 날보다 앞이 아닌 문서는 어떤 규칙으로도 기한이 `day` 보다 앞이 아님. `day` 는 그달 1일."""
    return add_months(day, -min([cycle.default_months, *(rule.months for rule in cycle.rules)]))


def review_due_on(row: Mapping[str, Any], cycle: DocumentReviewCycle) -> date | None:
    """점검 기한. 이 날까지는 낡은 문서가 아님. 점검하지 않는 문서는 None: `cycle.doc_types` 밖의 종류와, 회사가 올리지 않은 문서(현행 판에 접수가 없음 = 팩, `include_packs` 면 점검).
    `row` 는 문서의 `doc_type` · `last_verified_at` 과 현행 판의 `source_intake_id` · `created_at` · `head`(머리말이 든 앞부분).
    기준은 확인 시각과 현행 판 게시 시각 가운데 늦은 쪽의 날짜. 장(`chapter_id`)을 읽을 수 없으면 장을 적은 규칙에 맞지 않음."""
    own = row["source_intake_id"] is not None or cycle.include_packs
    if not own or row["doc_type"] not in cycle.doc_types:
        return None
    # 드라이버는 DB 시각을 UTC 로 주므로 한국 날짜로 바꿔 셈
    basis = max(t for t in (row["last_verified_at"], row["created_at"]) if t is not None).astimezone(KST).date()
    chapter = header_or_empty(row["head"]).get("chapter_id")
    return add_months(basis, _interval_months(cycle, row["doc_type"], chapter))


def review_overdue(row: Mapping[str, Any], cycle: DocumentReviewCycle, day: date) -> bool:
    """기한이 `day` 보다 앞인지. 점검하지 않는 문서는 늘 거짓."""
    due = review_due_on(row, cycle)
    return due is not None and due < day
