"""낡은 문서 배지 `unverified`(경계 계약 4.11): 달력 개월 더하기, 기준 날짜, 긴 주기 대상, scheduled 우선."""
from datetime import UTC, date, datetime, timedelta

import pytest

from rag_api.contracts.common import version_badge
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.review_cycle import add_months, review_due_on, review_overdue

CYCLE = DEFAULTS["document_review_cycle"]
TODAY = date(2026, 11, 25)


@pytest.mark.parametrize("start, months, end", [
    (date(2026, 3, 15), 6, date(2026, 9, 15)),
    (date(2026, 8, 31), 6, date(2027, 2, 28)),   # 달 끝은 그달 마지막 날
    (date(2027, 8, 31), 6, date(2028, 2, 29)),   # 윤년
    (date(2026, 3, 15), 12, date(2027, 3, 15)),
    (date(2026, 2, 28), 6, date(2026, 8, 28)),   # 말일이 아니면 같은 날(달 끝으로 늘리지 않음)
    (date(2026, 12, 31), 2, date(2027, 2, 28)),  # 해를 넘김
    (date(2024, 2, 29), 12, date(2025, 2, 28)),  # 윤일 + 12개월
    (date(2026, 1, 31), 1, date(2026, 2, 28)),
    (date(2026, 7, 15), 6, date(2027, 1, 15)),
])
def test_add_months_is_calendar_months_clamped_to_month_end(start, months, end):
    assert add_months(start, months) == end


def test_version_badge_scheduled_wins_over_unverified():
    future, past = date(2026, 11, 26), date(2026, 11, 25)
    assert version_badge(future, TODAY, stale=True) == "scheduled" and version_badge(future, TODAY) == "scheduled"
    assert version_badge(past, TODAY, stale=True) == "unverified" and version_badge(past, TODAY) is None  # 시행일 당일은 시행 예정 아님


HEAD = "---\ndoc_id: D\nchapter_id: {}\n---\n# 제목\n"


def stale(doc_type="official_policy", verified=None, created=datetime(2026, 5, 24, 9), head=HEAD.format("ch03"), cycle=CYCLE, intake=1):
    return review_overdue({"doc_type": doc_type, "source_intake_id": intake, "last_verified_at": verified, "created_at": created, "head": head}, cycle, TODAY)


@pytest.mark.parametrize("created, chapter, expected", [
    (datetime(2026, 5, 25), "ch03", False),  # 기준 + 6개월 = 오늘 → 아님
    (datetime(2026, 5, 24), "ch03", True),   # 하루 지나면 낡음
    (datetime(2025, 11, 25), "ch01", False),  # 긴 주기(12개월)도 같은 경계
    (datetime(2025, 11, 24), "ch01", True),
    (datetime(2026, 5, 24), "ch01", False),  # 같은 날짜가 긴 주기면 아직
])
def test_the_due_day_itself_is_not_stale(created, chapter, expected):
    assert stale(created=created, head=HEAD.format(chapter)) is expected


def test_basis_is_the_later_of_verified_and_published():
    assert stale(created=datetime(2026, 5, 24, 9)) and not stale(created=datetime(2026, 5, 25, 23, 59))  # 날짜로 비교(시각 무시)
    assert not stale(verified=datetime(2026, 11, 1), created=datetime(2025, 1, 1))  # 확인이 더 늦음
    assert not stale(verified=datetime(2025, 1, 1), created=datetime(2026, 11, 1))  # 게시(개정)가 더 늦음 = 확인으로 봄
    assert stale(verified=datetime(2025, 1, 1), created=datetime(2025, 2, 1))       # 둘 다 오래됨
    assert stale(verified=None, created=datetime(2025, 1, 1))                       # 확인 시각 없음 → 게시 시각만


def test_basis_day_is_the_korean_day_of_the_utc_time_from_the_database():
    at = datetime(2026, 5, 24, 15, tzinfo=UTC)  # 한국 05-25 00:00
    assert not stale(created=at) and stale(created=at - timedelta(seconds=1))


def test_long_interval_only_for_configured_chapter_and_official_policy():
    old = datetime(2025, 12, 1)  # 11개월 전: 짧은 주기면 낡음, 긴 주기면 아직
    assert not stale(created=old, head=HEAD.format("ch01"))
    assert stale(created=old, head=HEAD.format("ch02")) and stale(created=old, head=HEAD.format("ch10"))  # 다른 장
    assert stale("ojt_guide", created=old, head=HEAD.format("ch01"))  # 다른 종류는 ch01 이어도 짧은 주기
    assert stale(created=datetime(2025, 11, 24), head=HEAD.format("ch01"))  # 12개월도 지나면 낡음


@pytest.mark.parametrize("head", ["", "본문만\n", "---\ndoc_id: D\n---\n", "---\n: [\n---\n", "---\nchapter_id: [ch01]\n---\n",
                                  "---\nchapter_id: 1\n---\n", "---\n- a\n---\n",
                                  "---\nchapter_id: ch01\neffective_from: 2026-13-45\n---\n", "---\na: " + "[" * 3000 + "\n---\n"])
def test_missing_or_unreadable_chapter_is_the_short_interval(head):
    assert stale(created=datetime(2025, 12, 1), head=head)  # 11개월: 긴 주기였다면 낡지 않음


def test_the_first_matching_rule_decides_and_the_default_covers_the_rest():
    cycle = parse_setting("document_review_cycle", {"doc_types": ["official_policy", "ojt_guide", "standard_template"], "default_months": 1, "expiry_notice_days": 30, "rules": [
        {"doc_types": ["official_policy"], "chapters": ["ch01", "ch02"], "months": 2},
        {"doc_types": ["official_policy", "ojt_guide"], "chapters": [], "months": 3},
        {"doc_types": ["ojt_guide"], "chapters": ["ch01"], "months": 4}]})

    def due(doc_type, head):
        return review_due_on({"doc_type": doc_type, "source_intake_id": 1, "last_verified_at": None, "created_at": datetime(2026, 1, 31, 12), "head": head}, cycle)
    assert due("official_policy", HEAD.format("ch02")) == date(2026, 3, 31)
    assert due("official_policy", HEAD.format("ch03")) == due("official_policy", "머리말 없음") == date(2026, 4, 30)  # 장을 비운 규칙
    assert due("ojt_guide", HEAD.format("ch01")) == date(2026, 4, 30)  # 앞 규칙에 가려 넷째 달이 되지 않음
    assert due("standard_template", HEAD.format("ch01")) == date(2026, 2, 28)


def test_only_the_company_documents_are_reviewed_again():
    """서비스 기획서 v2.0 55줄 "자사 사내 문서에만 적용", 이용 시나리오 128줄 `company_internal`: 회사가 올린(접수가 있는) 문서.
    외부 참고 사례는 회사가 올려도 아님."""
    old, own = datetime(2020, 1, 1), ("official_policy", "ojt_guide", "standard_template")

    def reviewed(cycle, intake):
        return tuple(t for t in (*own, "benchmark_reference") if stale(t, created=old, cycle=cycle, intake=intake))
    assert reviewed(CYCLE, 1) == own and reviewed(CYCLE, None) == ()
    assert review_due_on({"doc_type": "official_policy", "source_intake_id": None, "last_verified_at": None, "created_at": old, "head": ""}, CYCLE) is None
    packs = parse_setting("document_review_cycle", CYCLE.model_dump(mode="json") | {"include_packs": True})
    assert reviewed(packs, 1) == reviewed(packs, None) == own
    cases = parse_setting("document_review_cycle", CYCLE.model_dump(mode="json") | {"doc_types": ["benchmark_reference"]})
    assert reviewed(cases, 1) == ("benchmark_reference",) and reviewed(cases, None) == ()
