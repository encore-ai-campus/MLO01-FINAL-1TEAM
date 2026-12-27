"""퇴사자 폐기: 누구를 고르는지. 확실하지 않으면 고르지 않음."""
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from rag_pipeline.offboarding.account_values import Values, wanted
from rag_pipeline.offboarding.accounts import Leave, Rule, choose
from rag_shared.audit import AccountEvent
from rag_shared.current_version import KST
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
    (event(days(30)), "inactive", "ready", 0),
    (event(days(29)), "inactive", "waiting", 0),  # 기다리는 날이 안 지남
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
    narrowed, longer = Rule(("퇴사",), RULE.since, RULE.until), Rule(RULE.reasons, RULE.since, days(365))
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


def test_the_login_name_is_looked_for_only_without_an_email():
    account = {"email": " Kim@Example.com ", "employee_no": None, "login_id": "kim0123"}
    assert wanted(account) == {"email": "kim@example.com"}
    assert wanted(account | {"email": None, "employee_no": " "}) == {"login_id": "kim0123"}


def test_the_values_are_not_shown():
    assert "kim@example.com" not in repr(Values({USER: {"email": "kim@example.com"}}, 0, frozenset()))
