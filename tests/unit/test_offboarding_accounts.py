"""퇴사자 폐기: 누구를 고르는지. 확실하지 않으면 고르지 않음."""
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from rag_pipeline.offboarding.accounts import Rule, Values, choose, wanted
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


def record(at, state="done"):
    return {USER: {"deactivated_at": at, "state": state}}


@pytest.mark.parametrize("found, status, chosen, unlisted", [
    (event(days(40)), "inactive", True, 0),
    (event(days(30)), "inactive", True, 0),
    (event(days(29)), "inactive", False, 0),  # 기다리는 날이 안 지남
    (event(days(101)), "inactive", False, 0),  # 켜기 전의 퇴사
    (event(days(40), reason="휴직"), "inactive", False, 1),
    (event(days(40), reason=None), "inactive", False, 1),
    (event(days(40), action="reactivate"), "active", False, 0),
    (event(days(40), action="reactivate"), "inactive", False, 0),  # 감사와 상태가 어긋나면 하지 않음
    (event(days(40)), "active", False, 0),
    (event(days(40)), "pending", False, 0),
])
def test_only_a_person_who_surely_left_is_chosen(found, status, chosen, unlisted):
    got = choose({}, [found], {USER: status}, RULE)
    assert (got.ready, got.stopped, got.unlisted) == ({USER: found.at} if chosen else {}, [], unlisted)


@pytest.mark.parametrize("state", ["open", "done"])
def test_a_recorded_person_stays_chosen_after_the_audit_left_the_database(state):
    assert choose(record(days(800), state), [], {USER: "inactive"}, RULE).ready == {USER: days(800)}
    assert choose(record(days(40), state), [event(days(40))], {USER: "inactive"}, RULE).ready == {USER: days(40)}


@pytest.mark.parametrize("found, status", [
    (None, "active"),
    (event(days(10), action="reactivate"), "active"),
    (event(days(10)), "inactive"),  # 되살아났다 다시 퇴사: 다시 기다림
    (event(days(40), reason="휴직"), "inactive"),  # 되살아났다 휴직
])
def test_a_recorded_person_who_came_back_is_stopped(found, status):
    got = choose(record(days(60)), [found] if found else [], {USER: status}, RULE)
    assert (got.ready, got.stopped) == ({}, [USER])


def test_a_person_who_came_back_is_chosen_again_only_after_leaving_again():
    assert choose(record(days(60), "reactivated"), [], {USER: "inactive"}, RULE).ready == {}
    assert choose(record(days(60), "reactivated"), [event(days(35))], {USER: "inactive"}, RULE).ready == {USER: days(35)}


def test_the_login_name_is_looked_for_only_without_an_email():
    account = {"email": " Kim@Example.com ", "employee_no": None, "login_id": "kim0123"}
    assert wanted(account) == {"email": "kim@example.com"}
    assert wanted(account | {"email": None, "employee_no": " "}) == {"login_id": "kim0123"}


def test_the_values_are_not_shown():
    assert "kim@example.com" not in repr(Values({USER: {"email": "kim@example.com"}}, 0, frozenset()))
