"""현행 문서의 점검 기한(경계 계약 4.11). APP 의 `unverified` 배지와 분기 점검 작업(`quarterly_overdue`)이 같은 계산을 씀."""
import calendar
from datetime import date, datetime

from rag_shared.current_version import KST
from rag_shared.version_header import split_header


def add_months(d: date, months: int) -> date:
    """달력 개월 더하기. 달 끝은 그달 마지막 날로 맞춤(2026-08-31 + 6 = 2027-02-28)."""
    year, month = divmod(d.month - 1 + months, 12)
    year, month = d.year + year, month + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def review_due_on(doc_type: str, last_verified_at: datetime | None, created_at: datetime, head: str, cfg) -> date:
    """점검 기한. 이 날까지는 낡은 문서가 아님. 기준은 확인 시각과 현행 판 게시 시각 가운데 늦은 쪽의 날짜.
    긴 주기는 현행 판 머리말(`head`)의 `chapter_id` 가 설정한 장이고 공식 사규일 때만. 장을 읽을 수 없으면 짧은 주기."""
    # 드라이버는 DB 시각을 UTC 로 주므로 한국 날짜로 바꿔 셈
    basis = max(t for t in (last_verified_at, created_at) if t is not None).astimezone(KST).date()
    chapter = split_header(head)[0].get("chapter_id")
    long_interval = doc_type == "official_policy" and chapter in cfg.long_interval_chapters
    return add_months(basis, cfg.verify_long_interval_months if long_interval else cfg.verify_interval_months)
