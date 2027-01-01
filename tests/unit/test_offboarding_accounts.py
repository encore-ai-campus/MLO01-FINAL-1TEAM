"""퇴사자 폐기: 누구를 고르는지. 확실하지 않으면 고르지 않음."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from uuid import UUID

import pytest

from rag_pipeline.offboarding.account_values import Values, wanted
from rag_pipeline.offboarding.accounts import Rule, choose
from rag_shared.audit import AccountEvent
from rag_shared.current_version import KST
from rag_shared.offboarding import Leave, removal_day
from rag_shared.policy_settings import DEFAULTS

NOW = datetime(2027, 6, 1, 1, tzinfo=KST)
RULE = Rule.of(DEFAULTS["offboarding_purge"], NOW - timedelta(days=100), NOW)
USER = UUID(int=7)
LEFT = "access_end_date_expired"


def days(n):
    return NOW - timedelta(days=n)


def event(at, action="deactivate", reason=LEFT):
    return AccountEvent(USER, at, action, reason)


def record(at, state="done", reason=LEFT, by_hand=False):
    return {USER: {"deactivated_at": at, "state": state, "reason": reason, "by_hand": by_hand}}


@pytest.mark.parametrize("found, status, place, unlisted", [
    (event(days(40)), "inactive", "ready", 0),
    (event(days(31)), "inactive", "ready", 0),  # 사이에 온전한 30일
    (event(days(30.9)), "inactive", "ready", 0),  # 새벽 3시에 꺼진 사람의 31번째 밤 1시
    (event(days(30)), "inactive", "waiting", 0),  # 날로 세므로 폐기의 시각을 옮겨도 같은 날
    (event(days(101)), "inactive", None, 0),  # 켜기 전의 퇴사
    (event(days(40), reason="휴직"), "inactive", None, 1),
    (event(days(40), reason=None), "inactive", None, 1),
    (event(days(40), action="reactivate"), "active", None, 0),
    (event(days(40), action="reactivate"), "inactive", None, 0),  # 감사와 상태가 어긋나면 하지 않음
    (event(days(40)), "active", None, 0),
    (event(days(40)), "pending", None, 0),
])
def test_only_a_person_who_surely_left_is_chosen(found, status, place, unlisted):
    got = choose({}, [found], {USER: status}, RULE)
    leave = {USER: Leave(found.at, LEFT)}
    assert (got.ready, got.waiting) == (leave if place == "ready" else {}, leave if place == "waiting" else {})
    assert (got.stopped, got.back, got.unlisted) == ([], [], unlisted)


@pytest.mark.parametrize("state", ["open", "done", "waiting", "stopped", "too_many"])
def test_a_recorded_person_stays_chosen_after_the_audit_left_the_database(state):
    assert choose(record(days(800), state), [], {USER: "inactive"}, RULE).ready == {USER: Leave(days(800), LEFT)}
    assert choose(record(days(40), state), [event(days(40))], {USER: "inactive"}, RULE).ready == {USER: Leave(days(40), LEFT)}


def test_a_recorded_person_is_judged_by_the_setting_of_the_night():
    narrowed, longer = (replace(RULE, policy=RULE.policy.model_copy(update=change)) for change in ({"reasons": ("퇴사",)}, {"wait_days": 365}))
    got = choose(record(days(60)), [], {USER: "inactive"}, narrowed)
    assert (got.ready, got.stopped, got.back) == ({}, [USER], [])
    got = choose(record(days(60)), [], {USER: "inactive"}, longer)
    assert (got.ready, got.waiting) == ({}, {USER: Leave(days(60), LEFT)})


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize("found, status", [
    (None, "active"),
    (event(days(10), action="reactivate"), "active"),
    (event(days(10), action="reactivate"), "inactive"),
    (event(days(40), reason="휴직"), "inactive"),  # 되살아났다 휴직
])
def test_a_recorded_person_who_came_back_is_stopped(found, status, by_hand):
    got = choose(record(days(60), by_hand=by_hand), [found] if found else [], {USER: status}, RULE)
    assert (got.ready, got.waiting, got.back) == ({}, {}, [USER])


def test_a_person_who_left_again_waits_again():
    got = choose(record(days(60)), [event(days(10))], {USER: "inactive"}, RULE)
    assert (got.ready, got.waiting) == ({}, {USER: Leave(days(10), LEFT)})


def test_a_person_who_came_back_is_chosen_again_only_after_leaving_again():
    back = record(days(60), "reactivated")
    assert choose(back, [], {USER: "inactive"}, RULE).ready == {}
    assert choose(back, [event(days(60))], {USER: "inactive"}, RULE).ready == {}  # 이미 되돌린 퇴사
    assert choose(back, [event(days(35))], {USER: "inactive"}, RULE).ready == {USER: Leave(days(35), LEFT)}


def test_a_person_picked_by_hand_is_judged_by_the_account_only():
    picked = record(days(1), reason=None, by_hand=True)
    assert choose(picked, [event(days(300), reason="휴직")], {USER: "inactive"}, RULE).ready == {USER: Leave(days(1), None, True)}


@pytest.mark.parametrize("last_day, first", [("2027-06-10", "2027-06-11"), ("2027-06-01", "2027-06-02"), ("2027-05-31", "2027-06-01"), ("2026-01-01", "2027-06-01")])  # 지난 날을 넣어도 기다리는 날은 꺼진 때부터
@pytest.mark.parametrize("late", [0, 1, 9])
@pytest.mark.parametrize("clock", ["00:01", "03:00", "14:00", "23:59"])
def test_the_purge_never_comes_before_the_planned_day(last_day, first, late, clock):
    """끄는 작업이 그날 몇 시에 돌든, 며칠을 거르든. 종료일 다음 날(지났으면 오늘) 꺼지면 바로 그날."""
    planned = RULE.policy.planned_removal(date.fromisoformat(last_day), date(2027, 6, 1))
    found = event(datetime.fromisoformat(f"{first}T{clock}+09:00") + timedelta(days=late))

    def chosen(day: date) -> bool:
        return bool(choose({}, [found], {USER: "inactive"}, Rule.of(RULE.policy, days(2000), datetime(day.year, day.month, day.day, 23, 59, tzinfo=KST))).ready)
    assert not chosen(planned - timedelta(days=1)) and chosen(planned + timedelta(days=late)) and chosen(planned) is (late == 0)


@pytest.mark.parametrize("found, held, want", [
    (event(days(10)), None, 21), (event(days(10), reason="휴직"), None, None), (event(days(10), action="reactivate"), None, None), (None, None, None),
    (None, record(days(10), "waiting"), 21), (event(days(10)), record(days(10), "waiting"), 21),  # 감사가 먼저 보관으로 나감
    (None, record(days(40), "done"), -9), (None, record(days(40), "stopped", reason="휴직"), None), (None, record(days(40), "reactivated"), None),
    (event(days(60), reason="휴직"), record(days(3), "done", reason=None, by_hand=True), -3),  # 짚은 날
    (event(days(5)), record(days(40), "done"), 26), (event(days(5), action="reactivate"), record(days(40), "done"), None),  # 기록한 뒤의 일
])
def test_the_shown_day_reads_what_the_purge_reads(found, held, want):
    held = held and held[USER]
    assert removal_day(RULE.policy, found, held) == (None if want is None else NOW.date() + timedelta(days=want))
    off = RULE.policy.model_copy(update={"enabled": False})  # 꺼 두었으면 이미 끝낸 것만
    assert removal_day(off, found, held) == (NOW.date() + timedelta(days=want) if want is not None and want < 0 else None)


def test_no_day_is_planned_when_the_reason_is_not_a_leave_or_the_calendar_ends():
    assert RULE.policy.model_copy(update={"reasons": ("퇴사",)}).planned_removal(date(2027, 1, 1), NOW.date()) is None
    assert RULE.policy.planned_removal(date.max, NOW.date()) is None


def test_the_login_name_is_looked_for_only_without_an_email():
    account = {"email": " Kim@Example.com ", "employee_no": None, "login_id": "kim0123"}
    assert wanted(account) == {"email": "kim@example.com"}
    assert wanted(account | {"email": None, "employee_no": " "}) == {"login_id": "kim0123"}


def test_the_values_are_not_shown():
    assert "kim@example.com" not in repr(Values({USER: {"email": "kim@example.com"}}, 0, frozenset()))
