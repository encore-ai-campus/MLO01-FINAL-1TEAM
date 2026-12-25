"""현행 문서의 점검 기한(경계 계약 4.11). APP 의 `unverified` 배지와 분기 점검 작업(`quarterly_overdue`)이 같은 계산을 씀."""
import calendar
from datetime import date, datetime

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
        if doc_type in rule.doc_types and (not rule.chapters or chapter in rule.chapters):
            return rule.months
    return cycle.default_months


def review_due_on(doc_type: str, last_verified_at: datetime | None, created_at: datetime, head: str,
                  cycle: DocumentReviewCycle) -> date:
    """점검 기한. 이 날까지는 낡은 문서가 아님. 기준은 확인 시각과 현행 판 게시 시각 가운데 늦은 쪽의 날짜.
    장은 현행 판 머리말(`head`)의 `chapter_id`. 읽을 수 없으면 장을 적은 규칙에 맞지 않음."""
    # 드라이버는 DB 시각을 UTC 로 주므로 한국 날짜로 바꿔 셈
    basis = max(t for t in (last_verified_at, created_at) if t is not None).astimezone(KST).date()
    chapter = header_or_empty(head).get("chapter_id")
    return add_months(basis, _interval_months(cycle, doc_type, chapter))
