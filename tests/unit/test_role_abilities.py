"""A급이 걸린 일(역할 설정의 `can`): 시스템 관리자에게서 빼는 것과 다른 역할에 주는 것. 문서를 바꾸는 판정은 규칙의 문장만 보고 따로 짠 `may_change` 와 견줌."""
import itertools
from types import SimpleNamespace

import pytest
from feature_rules import feature_rules
from feature_rules import without as without_jobs
from view_rules import person, with_roles

from rag_api.documents.admin.access import _review_access
from rag_api.documents.admin.acl import acl_refusal
from rag_api.settings.policies import PERMISSION_KEYS, jobs, may_edit, shown_keys
from rag_shared.policy.document_view import reader
from rag_shared.policy.features import features
from rag_shared.policy.permission import Action, Decision, decide, granted, hidden
from rag_shared.policy_settings import KEYS
from rag_shared.policy_settings.document_permissions import DEFAULT_DOCUMENT_PERMISSIONS, DocumentPermissions
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DocumentViewPermissions
from rag_shared.policy_settings.feature_permissions import DEFAULT_FEATURE_PERMISSIONS
from rag_shared.policy_settings.roles import DEFAULT_ROLES, RolesPolicy
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS

EVERY = ("change_a_access", "review_a", "edit_permissions")
SEALED = Decision(False, "grade_a_denied")
HEAD = {"name": "본부장", "grade_a": ["HR", "FIN"], "can": ["change_a_access"]}
ACCESS = tuple({"security_level": level, "allowed_depts": list(depts)} for level, depts in
               (("A", ["HR"]), ("A", ["LGL"]), ("A", ["HR", "LGL"]), ("B", ["HR"]), ("B", ["LGL"]), ("C", ["ALL_EMP"]), ("D", ["PUBLIC"])))


def policy(**changes) -> RolesPolicy:
    return RolesPolicy.model_validate(with_roles(**changes))


def without(ability: str) -> RolesPolicy:
    return policy(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"], "can": [name for name in EVERY if name != ability]})


def who(ctx, roles=DEFAULT_ROLES, views=DEFAULT_DOCUMENT_VIEW_PERMISSIONS):
    return reader(ctx, views, roles)


def doc(access, owner="HR") -> dict:
    return {"dept_owner": owner, "doc_type": "official_policy", **access}


def test_the_company_administrator_can_do_all_and_nobody_else_by_default():
    assert who(person("COMPANY_ADMIN", None)).can == who(person("ADMIN")).can == frozenset(EVERY)
    for ctx in (person("DEPT_MANAGER"), person("EMPLOYEE"), person("GHOST"), person("COMPANY_ADMIN", status="PENDING"), person("ADMIN", status="REJECTED"), person(kind="system"), person(kind="anonymous")):
        assert who(ctx).can == frozenset()


def test_an_administrator_without_the_ability_does_not_change_grade_a():
    """앞이나 뒤가 A급이면. A급이 걸리지 않은 것은 그대로 됨."""
    a, c = doc(ACCESS[1]), doc(ACCESS[5])
    for roles, want in ((DEFAULT_ROLES, None), (without("change_a_access"), SEALED), (without("review_a"), None)):
        g = granted(who(person("ADMIN"), roles), DEFAULT_DOCUMENT_PERMISSIONS.rules)
        assert acl_refusal(g, a, ACCESS[4]) == acl_refusal(g, c, ACCESS[0]) == acl_refusal(g, a, {"dept_owner": "FIN"}) == want
        assert acl_refusal(g, c, ACCESS[3]) is None and decide(g, Action.UNPUBLISH, a).allowed
        assert decide(g, Action.ROLLBACK, c, ACCESS[0]) == (want or Decision(True))  # 되돌려서 A급이 되는 것도 같은 바꾸기
        assert decide(g, Action.ROLLBACK, doc(ACCESS[0]), ACCESS[0]) == Decision(True)


def test_an_administrator_without_the_review_ability_reviews_only_what_is_visible():
    unseen, seen = doc(ACCESS[1]), doc(ACCESS[0])
    target = {"head": "---\nsecurity_level: A\nallowed_depts: [LGL]\n---\n"}
    for roles, blocked in ((DEFAULT_ROLES, False), (without("review_a"), True), (without("change_a_access"), False)):
        reviewer = who(person("ADMIN"), roles)
        g = granted(reviewer, DEFAULT_UPLOAD_REVIEW_PERMISSIONS.review_rules)
        assert _review_access(reviewer, unseen, target) == (blocked, "grade_a_denied")
        for action in (Action.APPROVE, Action.REJECT):
            assert decide(g, action, unseen, unseen) == (hidden("A") if blocked else Decision(True))
            assert decide(g, action, seen, seen) == Decision(True)
        manage = granted(reviewer, DEFAULT_DOCUMENT_PERMISSIONS.rules)
        assert decide(manage, Action.BROWSE, unseen).allowed  # 관리 목록의 예외는 남음(14차 37줄)
        assert decide(manage, Action.VIEW_REJECTIONS, unseen).allowed is not blocked


def may_change(sees, ability: bool, covered: bool, now: dict, after: dict) -> bool:
    """시스템 관리자가 아닌 사람의 열람 값 바꾸기: 규칙이 닿고 지금 문서를 볼 수 있어야 하고, 앞이나 뒤가 A급이면 그 일이 있고 바뀐 문서도 볼 수 있어야 함."""
    if not (covered and sees(now)):
        return False
    if "A" not in (now["security_level"], after["security_level"]):
        return True
    return ability and sees(after)


@pytest.mark.parametrize("ability, scope", itertools.product((True, False), (["HR"], ["FIN"], "all")), ids=str)
def test_a_company_role_changes_grade_a_only_between_documents_it_sees(ability, scope):
    """본부장은 인사 · 재무의 A급을 봄. 법무의 문서를 끌어오거나, 자기가 못 보게 밀어내지 못함."""
    ctx = person("DIVISION_HEAD", "FIN")
    roles = policy(DIVISION_HEAD=HEAD if ability else {key: value for key, value in HEAD.items() if key != "can"})
    views = DocumentViewPermissions.model_validate({"rules": [{"who": {"roles": ["DIVISION_HEAD"]}, "allowed_depts": ["ALL_EMP", "own_dept", "HR"]}], "hide_answers_citing_levels": []})
    rules = DocumentPermissions.model_validate({"rules": [{"who": {"roles": ["DIVISION_HEAD"]}, "actions": ["update_acl"], "scope": scope}]}).rules
    g = granted(who(ctx, roles, views), rules)

    def sees(access):
        return bool({"PUBLIC", "ALL_EMP", "FIN", "HR"} & set(access["allowed_depts"]))
    found = set()
    for now, after in itertools.product(ACCESS, repeat=2):
        allowed = acl_refusal(g, doc(now), after) is None
        assert allowed is may_change(sees, ability, scope in ("all", ["HR"]), now, after), (now, after)
        found.add(allowed)
    assert found == ({True, False} if scope != ["FIN"] else {False})


def test_changing_the_owner_of_grade_a_needs_the_access_rule_too():
    """소관만 바꾸는 규칙으로 A급을 다른 부서에 넘기지 못함."""
    roles = policy(DIVISION_HEAD=HEAD)
    for actions, want in ((["change_owner"], SEALED), (["change_owner", "update_acl"], None)):
        views = SimpleNamespace(rules=DocumentViewPermissions.model_validate({"rules": [{"who": {"roles": ["DIVISION_HEAD"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []}).rules)
        rules = DocumentPermissions.model_validate({"rules": [{"who": {"roles": ["DIVISION_HEAD"]}, "actions": actions, "scope": "all"}]}).rules
        assert acl_refusal(granted(who(person("DIVISION_HEAD"), roles, views), rules), doc(ACCESS[0]), {"dept_owner": "FIN"}) == want


def held(role: str, roles: RolesPolicy, screens=DEFAULT_FEATURE_PERMISSIONS) -> frozenset[str]:
    return jobs(features(who(person(role), roles), screens.rules))


def edits(role: str, roles: RolesPolicy, key: str, screens=DEFAULT_FEATURE_PERMISSIONS) -> bool:
    return may_edit(person(role), held(role, roles, screens), key)


def shown(role: str, roles: RolesPolicy, screens=DEFAULT_FEATURE_PERMISSIONS) -> list[str]:
    return shown_keys(held(role, roles, screens))


@pytest.mark.parametrize("key", ["document_permissions", "upload_review_permissions", "document_view_permissions", "account_permissions"])
def test_who_edits_the_permission_settings(key):
    editor = policy(EDITOR={"name": "권한 담당", "can": ["edit_permissions"]})
    assert [edits(role, editor, key) for role in ("COMPANY_ADMIN", "ADMIN", "EDITOR", "DEPT_MANAGER", "EMPLOYEE")] == [True, True, True, False, False]
    assert not edits("ADMIN", without("edit_permissions"), key) and edits("COMPANY_ADMIN", without("edit_permissions"), key)


def test_who_edits_and_sees_the_other_settings():
    """역할은 전사 관리자만. 기본값에서 시스템 관리자는 역할 말고 모두 고치고 모두 봄."""
    editor = policy(EDITOR={"name": "권한 담당", "can": ["edit_permissions"]})
    assert [edits(role, editor, "roles") for role in ("COMPANY_ADMIN", "ADMIN", "EDITOR")] == [True, False, False]
    assert [edits(role, editor, "feedback_policy") for role in ("COMPANY_ADMIN", "ADMIN", "EDITOR")] == [True, True, False]
    assert shown("ADMIN", DEFAULT_ROLES) == shown("COMPANY_ADMIN", editor) == list(KEYS) and [key for key in KEYS if not edits("ADMIN", DEFAULT_ROLES, key)] == ["roles"]
    assert set(shown("EDITOR", editor)) < set(shown("COMPANY_ADMIN", editor))
    assert set(shown("EDITOR", editor)) <= {*PERMISSION_KEYS, "roles"} and shown("DEPT_MANAGER", editor) == []


def test_the_settings_shown_are_the_sum_of_the_jobs():
    """`edit_settings` 를 받은 사람은 권한 설정과 역할 말고 모두, `edit_permissions` 만 남은 시스템 관리자는 그 다섯과 역할만."""
    permissions = [key for key in KEYS if key in (*PERMISSION_KEYS, "roles")]
    rest = [key for key in KEYS if key not in permissions]
    given = feature_rules(("EMPLOYEE", "all", ["edit_settings"]))
    assert shown("EMPLOYEE", DEFAULT_ROLES, given) == rest == [key for key in KEYS if edits("EMPLOYEE", DEFAULT_ROLES, key, given)]
    assert shown("ADMIN", DEFAULT_ROLES, without_jobs("edit_settings")) == permissions and shown("ADMIN", without("edit_permissions")) == rest
    assert not edits("ADMIN", DEFAULT_ROLES, "feedback_policy", without_jobs("edit_settings")) and edits("ADMIN", DEFAULT_ROLES, "roles_permissions_typo")
    assert shown("COMPANY_ADMIN", DEFAULT_ROLES, feature_rules()) == list(KEYS) and shown("ADMIN", without("edit_permissions"), without_jobs("edit_settings")) == []


def test_the_permission_settings_are_the_five_by_name():
    """이름으로 고름. 새 권한 설정을 더하면 여기서 알아채고, `edit_permissions` 의 설명도 함께 고침."""
    assert sorted(PERMISSION_KEYS) == ["account_permissions", "document_permissions", "document_view_permissions", "feature_permissions", "upload_review_permissions"]
