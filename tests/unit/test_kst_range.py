"""KST 날짜 구간 · UTC 분기 시작(9경로 계획 v0.2 0.3 절)."""
from datetime import UTC, date, datetime, timedelta

from rag_shared.current_version import KST, kst_date_range, quarter_start


def test_kst_date_range_is_inclusive_kst_days_as_half_open_kst():
    start, end = kst_date_range(date(2026, 1, 1), date(2026, 12, 31))
    assert start == datetime(2026, 1, 1, tzinfo=KST)
    assert end == datetime(2027, 1, 1, tzinfo=KST)
    assert (start.isoformat(), end.isoformat()) == ("2026-01-01T00:00:00+09:00", "2027-01-01T00:00:00+09:00")
    assert start.utcoffset() == end.utcoffset() == timedelta(hours=9) and start.tzinfo is KST


def test_kst_date_range_single_day_and_leap_day():
    assert kst_date_range(date(2028, 2, 29), date(2028, 2, 29)) == (
        datetime(2028, 2, 29, tzinfo=KST), datetime(2028, 3, 1, tzinfo=KST))


def test_quarter_start_wraps_years():
    now = datetime(2026, 2, 10, tzinfo=UTC)
    index = now.year * 4 + (now.month - 1) // 3
    assert quarter_start(index) == datetime(2026, 1, 1, tzinfo=UTC)
    assert quarter_start(index - 3) == datetime(2025, 4, 1, tzinfo=UTC)
    assert quarter_start(index + 1) == datetime(2026, 4, 1, tzinfo=UTC)
    assert quarter_start(2026 * 4 + 3 + 1) == datetime(2027, 1, 1, tzinfo=UTC)
