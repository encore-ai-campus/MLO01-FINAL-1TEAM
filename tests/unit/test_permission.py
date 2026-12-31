"""권한 규칙(`rag_shared.policy.permission`): 판정의 차례, 바뀔 값, 핵심 보호, 받지 않는 값."""
import random
from typing import get_args
from uuid import UUID

import pytest
from pydantic import ValidationError
from test_protection import person

from readers import default_reader
from rag_shared.auth_context import AuthContext
from rag_shared.policy.document_view import other_dept
from rag_shared.policy.permission import CHANGES, GATES, JUDGED_AFTER, JUDGED_WITH_VERSION, RESTORES, Action, Decision, Granted, allowed_actions, decide, granted, permitted
from rag_shared.policy.permission_sql import any_of, visible_clauses
from rag_shared.policy_settings.document_permissions import DEFAULT_DOCUMENT_PERMISSIONS, DocumentPermissions, ManageAction
from rag_shared.policy_settings.document_workflow_policy import ALL_ROLES
from rag_shared.sql import Sql

OPEN = {"doc_type": "official_policy", "security_level": "C", "allowed_depts": ["ALL_EMP"], "dept_owner": "FIN"}
A_FIN = OPEN | {"security_level": "A", "allowed_depts": ["FIN"]}
A_HR = A_FIN | {"allowed_depts": ["HR"]}  # 재무팀 소관인데 인사팀만 읽음
HIDDEN, SEALED, NO_RULE = Decision(False, "grade_a_denied", hidden=True), Decision(False, "grade_a_denied"), Decision(False, "role_required")
MANAGE = [Action(name) for name in get_args(ManageAction)]


def to(doc: dict) -> dict:
    """바뀔 칸만."""
    return {key: doc[key] for key in JUDGED_AFTER}


def rules(*items: dict):
    return DocumentPermissions.model_validate({"rules": [{"scope": "all", **item} for item in items]}).rules


def given(ctx, *actions: str, **more) -> Granted:
    return granted(default_reader(ctx), rules({"who": {"roles": [ctx.role]}, "actions": actions, **more}))


def test_other_dept_of_a_view_is_another_business_dept_and_unknown_without_a_dept():
    """열람 기록의 `other_dept`: 소관이 내 부서도 전사 공통도 아님. 볼 수 있는지와는 상관없음."""
    mine = person("DEPT_MANAGER", "FIN", extra=["HR"])
    assert [other_dept(mine, dept) for dept in ("FIN", "HR", "COMMON", "LGL")] == [False, False, False, True]
    assert [other_dept(person("COMPANY_ADMIN", "HR"), dept) for dept in ("HR", "COMMON", "FIN")] == [False, False, True]
    nobody = AuthContext(principal_type="anonymous", active_pack="base", snapshot_at=mine.snapshot_at)
    for ctx in (nobody, *(person("EMPLOYEE", dept) for dept in (None, "", " "))):
        assert [other_dept(ctx, dept) for dept in ("FIN", "COMMON")] == [None, None]
    assert other_dept(person("EMPLOYEE", None, extra=["HR"]), "FIN") is True


def test_every_action_has_a_gate():
    assert set(GATES) == set(Action) and RESTORES < CHANGES


def test_the_company_administrator_is_not_written_in_any_rule_and_does_everything():
    company_admin = granted(default_reader(person("COMPANY_ADMIN", None)), ())
    assert permitted(company_admin, *Action) and not company_admin.needs_dept and any_of(visible_clauses(company_admin)) == Sql("TRUE")
    for doc in (OPEN, A_FIN, A_HR):
        assert allowed_actions(company_admin, doc, MANAGE) == MANAGE
        assert all(decide(company_admin, action, doc, to(A_HR)) == Decision(True) for action in Action)
    assert not permitted(granted(default_reader(person("COMPANY_ADMIN", "FIN", status="PENDING")), ()), *Action)


def test_core_protection_is_asked_before_the_rules():
    """규칙이 없어도 숨길 문서는 숨김으로 답해야 403 으로 있다는 것이 드러나지 않음."""
    employee = person("EMPLOYEE", "FIN")
    for action in MANAGE:
        assert decide(given(employee, "browse"), action, A_HR, A_HR) == HIDDEN
    assert decide(given(employee, "browse"), Action.UNPUBLISH, OPEN) == NO_RULE
    assert decide(given(employee, "unpublish"), Action.UNPUBLISH, OPEN) == Decision(True)


@pytest.mark.parametrize("action", sorted(CHANGES | JUDGED_WITH_VERSION))
def test_a_changing_action_must_say_what_it_writes(action):
    with pytest.raises(ValueError, match="needs the values it will write"):
        decide(granted(default_reader(person("ADMIN", "FIN")), DEFAULT_DOCUMENT_PERMISSIONS.rules), action, OPEN)


@pytest.mark.parametrize("then", [{"dept_owner": "HR"}, {"security_level": "B", "is_discoverable": True}, dict(OPEN)])
def test_a_changed_value_nobody_compares_is_an_error(then):
    """조용히 버리면, 새 소관 부서까지 봐야 하는 자리가 판정된 줄 알고 넘어감."""
    with pytest.raises(ValueError, match="changed values are not judged"):
        decide(given(person("ADMIN", "FIN"), "change_owner"), Action.CHANGE_OWNER, OPEN, then)


@pytest.mark.parametrize("action", [Action.UPDATE_ACL, Action.CHANGE_OWNER])
def test_only_an_admin_changes_who_reads_a_grade_a_document(action):
    manager, admin = (given(person(role, "FIN"), action.value) for role in ("DEPT_MANAGER", "ADMIN"))
    chief = granted(default_reader(person("COMPANY_ADMIN", "FIN")), DEFAULT_DOCUMENT_PERMISSIONS.rules)
    for now, then in ((OPEN, A_FIN), (A_FIN, A_FIN)):
        assert decide(manager, action, now, to(then)) == SEALED and decide(admin, action, now, to(then)) == Decision(True)
    # 기본 ADMIN 은 자기 부서 A급도 못 보므로, A_FIN -> OPEN 은 못 보던 문서를 자기에게 여는 변경이라 막힘(전사 관리자는 허용)
    assert decide(manager, action, A_FIN, to(OPEN)) == SEALED
    assert decide(admin, action, A_FIN, to(OPEN)) == Decision(False, "role_required", audited=True)
    assert decide(chief, action, A_FIN, to(OPEN)) == Decision(True)
    assert decide(manager, action, OPEN, OPEN) == Decision(True)


@pytest.mark.parametrize("action", sorted(RESTORES))
def test_only_an_admin_turns_a_document_into_grade_a_by_restoring(action):
    manager, admin = (given(person(role, "FIN"), action.value) for role in ("DEPT_MANAGER", "ADMIN"))
    assert decide(manager, action, OPEN, to(A_FIN)) == SEALED and decide(admin, action, OPEN, to(A_FIN)) == Decision(True)
    assert decide(manager, action, A_FIN, A_FIN) == Decision(True)  # 이미 A급인 자기 부서 문서는 회사가 열었으면 됨
    assert decide(admin, action, A_HR, A_HR) == HIDDEN


def test_both_the_current_and_the_changed_document_must_fit_the_rules():
    g = given(person("ADMIN", "FIN"), "rollback", "update_acl", doc_types=["official_policy"], security_levels=["C", "D"])
    assert decide(g, Action.ROLLBACK, OPEN, OPEN).allowed
    assert decide(g, Action.ROLLBACK, OPEN, {"doc_type": "ojt_guide", "security_level": "C"}) == NO_RULE
    assert decide(g, Action.UPDATE_ACL, OPEN, {"security_level": "B"}) == NO_RULE
    assert decide(g, Action.UPDATE_ACL, OPEN | {"security_level": "B"}, to(OPEN)) == NO_RULE


def test_the_list_for_the_screen_is_what_decide_says_for_each_action():
    """무작위 규칙과 문서. 한 번에 모은 답과 하나씩 물은 답."""
    rnd, opened = random.Random(26), 0
    kinds, depts = ("official_policy", "ojt_guide"), (["HR"], ["FIN"], ["HR", "FIN"], ["LGL"])
    people = [person(role, dept, extra) for role in ALL_ROLES for dept in ("HR", "FIN", None, " ") for extra in ((), ("FIN",))]
    docs = [{"doc_type": kind, "security_level": level, "allowed_depts": allowed, "dept_owner": owner}
            for kind in kinds for level in "ABCD" for allowed in depts for owner in ("HR", "FIN")]
    for _ in range(1500):
        some = rules(*({"who": {"roles": rnd.sample(ALL_ROLES, rnd.randint(1, 4)), "depts": rnd.choice([["*"], ["HR"]])}, "actions": rnd.sample([str(a) for a in MANAGE], rnd.randint(1, 6)),
                        "scope": rnd.choice(["all", "own_dept", ["FIN"]]), "doc_types": rnd.sample(kinds, rnd.randint(1, 2)), "security_levels": rnd.sample("ABCD", rnd.randint(1, 4))}
                       for _ in range(rnd.randint(1, 4))))
        g, doc = granted(default_reader(rnd.choice(people)), some), rnd.choice(docs)
        found = allowed_actions(g, doc, MANAGE)
        assert found == [action for action in MANAGE if decide(g, action, doc, doc).allowed], (some, g.ctx, doc)
        opened += len(found)
    assert opened > 500


def test_who_matches_on_role_primary_department_and_account_together():
    rule = {"who": {"roles": ["EMPLOYEE"], "depts": ["HR"], "users": [str(UUID(int=1))]}, "actions": ["extend"]}
    assert permitted(granted(default_reader(person("EMPLOYEE", "HR")), rules(rule)), Action.EXTEND)
    others = [person("NEW_HIRE", "HR"), person("EMPLOYEE", "FIN", ["HR"]), person("EMPLOYEE", None), person("EMPLOYEE", "HR", status="REJECTED")]
    assert not any(granted(default_reader(ctx), rules(rule)).rules for ctx in others)
    other_account = rules(rule | {"who": rule["who"] | {"users": [str(UUID(int=2))]}})
    assert not granted(default_reader(person("EMPLOYEE", "HR")), other_account).rules


@pytest.mark.parametrize("dept", [None, "", " "])
def test_own_department_needs_a_department(dept):
    g = granted(default_reader(person("DEPT_MANAGER", dept)), DEFAULT_DOCUMENT_PERMISSIONS.rules)
    assert g.needs_dept and any_of(visible_clauses(g)) == Sql("FALSE")
    for owner in ("FIN", dept):  # 소관이 빈 문서와도 맞지 않음
        assert not decide(g, Action.BROWSE, OPEN | {"dept_owner": owner}).allowed
    assert not granted(default_reader(person("ADMIN", dept)), DEFAULT_DOCUMENT_PERMISSIONS.rules).needs_dept


@pytest.mark.parametrize("dept", [None, "", " "])
def test_a_rule_that_does_not_need_the_department_still_works_without_it(dept):
    ctx = person("ADMIN", dept)
    both = granted(default_reader(ctx), rules({"who": {"roles": ["ADMIN"]}, "scope": "own_dept", "actions": ["extend"]},
                              {"who": {"roles": ["ADMIN"]}, "scope": ["LGL"], "actions": ["verify"]}))
    assert not both.needs_dept and [decide(both, Action.BROWSE, OPEN | {"dept_owner": owner}).allowed for owner in ("FIN", "LGL", dept)] == [False, True, False]
    assert any_of(visible_clauses(both)) == Sql("(d.dept_owner = ANY($?::text[]))", (["LGL"],))
    assert not granted(default_reader(ctx), ()).needs_dept


def test_whatever_can_be_done_can_be_seen():
    assert rules({"who": {"roles": ["EMPLOYEE"]}, "actions": ["extend"]})[0].actions == ("browse", "extend")


GOOD = {"who": {"roles": ["EMPLOYEE"]}, "actions": ["extend"], "scope": "all"}


@pytest.mark.parametrize("change", [
    {"who": {"roles": []}}, {"who": {"roles": ["COMPANY_ADMIN"]}}, {"who": {}}, {"who": {"roles": ["ADMIN", "ADMIN"]}},
    {"who": {"roles": ["ADMIN"], "depts": []}}, {"who": {"roles": ["ADMIN"], "depts": ["*", "HR"]}}, {"who": {"roles": ["ADMIN"], "depts": ["own_dept"]}},
    {"who": {"roles": ["ADMIN"], "users": []}}, {"who": {"roles": ["ADMIN"], "users": ["A" * 8 + "-0000-0000-0000-000000000000"]}},
    {"actions": []}, {"actions": ["approve"]}, {"actions": ["extend", "extend"]},
    {"scope": []}, {"scope": ["*"]}, {"scope": ["all"]}, {"scope": ["own_dept", "FIN"]}, {"scope": ["FIN", "FIN"]}, {"scope": [" FIN"]}, {"scope": 1},
    {"doc_types": []}, {"security_levels": []}, {"security_levels": ["E"]}, {"note": "모르는 칸"},
])
def test_values_that_could_open_or_close_by_mistake_are_refused(change):
    with pytest.raises(ValidationError):
        DocumentPermissions.model_validate({"rules": [GOOD | change]})


def test_an_empty_rule_list_is_refused():
    with pytest.raises(ValidationError):
        DocumentPermissions.model_validate({"rules": []})
