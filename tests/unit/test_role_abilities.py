"""A급이 걸린 일(역할 설정의 `can`): 시스템 관리자에게서 빼는 것과 다른 역할에 주는 것. 문서를 바꾸는 판정은 규칙의 문장만 보고 따로 짠 `may_change` 와 견줌."""
import itertools
from types import SimpleNamespace

import pytest
from feature_rules import feature_rules
from feature_rules import without as without_jobs
from view_rules import person, with_roles

from rag_api.documents.admin.access import Access, _review_access, allowed_actions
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
from rag_shared.workflow_policy import PendingVersion, evaluate_review, review_decision

BY_DEFAULT = ("change_a_access", "review_a", "edit_permissions")  # 시스템 관리자
EVERY = (*BY_DEFAULT, "open_extra_a")
SEALED = Decision(False, "grade_a_denied")
HEAD = {"name": "본부장", "grade_a": ["HR", "FIN"], "can": ["change_a_access"]}
ACCESS = tuple({"security_level": level, "allowed_depts": list(depts)} for level, depts in
               (("A", ["HR"]), ("A", ["LGL"]), ("A", ["HR", "LGL"]), ("B", ["HR"]), ("B", ["LGL"]), ("C", ["ALL_EMP"]), ("D", ["PUBLIC"])))


def policy(**changes) -> RolesPolicy:
    return RolesPolicy.model_validate(with_roles(**changes))


def without(ability: str) -> RolesPolicy:
    return policy(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"], "can": [name for name in BY_DEFAULT if name != ability]})


def who(ctx, roles=DEFAULT_ROLES, views=DEFAULT_DOCUMENT_VIEW_PERMISSIONS):
    return reader(ctx, views, roles)


def doc(access, owner="HR") -> dict:
    return {"dept_owner": owner, "doc_type": "official_policy", **access}


def test_the_company_administrator_can_do_all_and_nobody_else_by_default():
    assert who(person("COMPANY_ADMIN", None)).can == frozenset(EVERY)
    assert who(person("ADMIN")).can == frozenset({"change_a_access"})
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
        assert decide(g, Action.ROLLBACK, doc(ACCESS[0]), ACCESS[0]) == (hidden("A") if roles is DEFAULT_ROLES else Decision(True))


def test_an_administrator_without_the_review_ability_reviews_only_what_is_visible():
    unseen, own_a, seen_b = doc(ACCESS[1]), doc(ACCESS[0]), doc(ACCESS[3])
    target = {"head": "---\nsecurity_level: A\nallowed_depts: [LGL]\n---\n"}
    with_review = policy(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["change_a_access", "review_a"]})
    for roles, blocked in ((DEFAULT_ROLES, True), (with_review, False), (without("change_a_access"), False)):
        reviewer = who(person("ADMIN"), roles)
        g = granted(reviewer, DEFAULT_UPLOAD_REVIEW_PERMISSIONS.review_rules)
        assert _review_access(reviewer, unseen, target) == (blocked, "grade_a_denied")
        for action in (Action.APPROVE, Action.REJECT):
            assert decide(g, action, unseen, unseen) == (hidden("A") if blocked else Decision(True))
            assert decide(g, action, own_a, own_a) == (hidden("A") if roles is DEFAULT_ROLES else Decision(True))
            assert decide(g, action, seen_b, seen_b) == Decision(True)
        manage = granted(reviewer, DEFAULT_DOCUMENT_PERMISSIONS.rules)
        assert decide(manage, Action.BROWSE, unseen).allowed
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
    assert [edits(role, editor, key) for role in ("COMPANY_ADMIN", "ADMIN", "EDITOR", "DEPT_MANAGER", "EMPLOYEE")] == [True, False, True, False, False]
    assert edits("ADMIN", without("review_a"), key) and edits("COMPANY_ADMIN", DEFAULT_ROLES, key)


def test_who_edits_and_sees_the_other_settings():
    """역할은 전사 관리자만. 기본값에서 시스템 관리자는 `edit_settings`(권한 설정 · 역할 제외)만 고치고 봄."""
    permissions = [key for key in KEYS if key in (*PERMISSION_KEYS, "roles")]
    rest = [key for key in KEYS if key not in permissions]
    editor = policy(EDITOR={"name": "권한 담당", "can": ["edit_permissions"]})
    assert [edits(role, editor, "roles") for role in ("COMPANY_ADMIN", "ADMIN", "EDITOR")] == [True, False, False]
    assert [edits(role, editor, "feedback_policy") for role in ("COMPANY_ADMIN", "ADMIN", "EDITOR")] == [True, True, False]
    assert shown("ADMIN", DEFAULT_ROLES) == rest and [key for key in KEYS if not edits("ADMIN", DEFAULT_ROLES, key)] == permissions
    assert shown("ADMIN", without("review_a")) == shown("COMPANY_ADMIN", editor) == list(KEYS) and [key for key in KEYS if not edits("ADMIN", without("review_a"), key)] == ["roles"]
    assert set(shown("EDITOR", editor)) < set(shown("COMPANY_ADMIN", editor))
    assert set(shown("EDITOR", editor)) <= {*PERMISSION_KEYS, "roles"} and shown("DEPT_MANAGER", editor) == []


def test_the_settings_shown_are_the_sum_of_the_jobs():
    """`edit_settings` 를 받은 사람은 권한 설정과 역할 말고 모두, `edit_permissions` 만 받은 관리자는 그 다섯과 역할만."""
    permissions = [key for key in KEYS if key in (*PERMISSION_KEYS, "roles")]
    rest = [key for key in KEYS if key not in permissions]
    given = feature_rules(("EMPLOYEE", "all", ["edit_settings"]))
    assert shown("EMPLOYEE", DEFAULT_ROLES, given) == rest == [key for key in KEYS if edits("EMPLOYEE", DEFAULT_ROLES, key, given)]
    assert shown("ADMIN", without("review_a"), without_jobs("edit_settings")) == permissions and shown("ADMIN", DEFAULT_ROLES) == rest
    assert not edits("ADMIN", DEFAULT_ROLES, "feedback_policy", without_jobs("edit_settings")) and edits("ADMIN", DEFAULT_ROLES, "roles_permissions_typo")
    assert shown("COMPANY_ADMIN", DEFAULT_ROLES, feature_rules()) == list(KEYS) and shown("ADMIN", DEFAULT_ROLES, without_jobs("edit_settings")) == []


def test_the_permission_settings_are_the_five_by_name():
    """이름으로 고름. 새 권한 설정을 더하면 여기서 알아채고, `edit_permissions` 의 설명도 함께 고침."""
    assert sorted(PERMISSION_KEYS) == ["account_permissions", "document_permissions", "document_view_permissions", "feature_permissions", "upload_review_permissions"]


def test_admin_cannot_open_an_unseen_document_to_self():
    """못 보던 문서가 바뀐 뒤 자기에게 열리면 막고, 열리지 않는 바꾸기는 됨. 전사 관리자는 해당 없음."""
    admin = granted(who(person("ADMIN", "HR")), DEFAULT_DOCUMENT_PERMISSIONS.rules)
    admin_with_own_a = granted(who(person("ADMIN", "HR"), policy(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["change_a_access"]})),
                               DEFAULT_DOCUMENT_PERMISSIONS.rules)
    chief = granted(who(person("COMPANY_ADMIN", "HR")), DEFAULT_DOCUMENT_PERMISSIONS.rules)
    fin_b = doc({"security_level": "B", "allowed_depts": ["FIN"]}, owner="FIN")
    fin_a = doc({"security_level": "A", "allowed_depts": ["FIN"]}, owner="FIN")
    hr_a = doc({"security_level": "A", "allowed_depts": ["HR"]}, owner="HR")
    blocked = Decision(False, "role_required", audited=True)
    # 못 보던 문서에 자기 부서를 넣거나 등급을 내려 자기에게 여는 바꾸기 → 막힘(acl_denied 대상)
    assert acl_refusal(admin, fin_b, {"security_level": "B", "allowed_depts": ["FIN", "HR"]}) == blocked
    assert acl_refusal(admin, fin_a, {"security_level": "B", "allowed_depts": ["FIN", "HR"]}) == blocked
    assert acl_refusal(admin, fin_a, {"security_level": "C", "allowed_depts": ["ALL_EMP"]}) == blocked
    assert acl_refusal(admin, hr_a, {"security_level": "B", "allowed_depts": ["HR"]}) == blocked
    # 기본 ADMIN 은 자기 부서 A급도 못 보므로 fin_a 에 HR 을 넣어도 여전히 못 봄; 명시적으로 grade_a: ["own_dept"] 를 받으면 자기에게 열려 막힘
    assert acl_refusal(admin, fin_a, {"security_level": "A", "allowed_depts": ["FIN", "HR"]}) is None
    assert acl_refusal(admin_with_own_a, fin_a, {"security_level": "A", "allowed_depts": ["FIN", "HR"]}) == blocked
    # 일반 규칙 부족 거절(audited=False)과 구분
    fin_mgr = granted(who(person("DEPT_MANAGER", "FIN")), DEFAULT_DOCUMENT_PERMISSIONS.rules)
    assert acl_refusal(fin_mgr, fin_b, {"security_level": "B", "allowed_depts": ["FIN", "LGL"]}) == Decision(False, "role_required")
    # 자기에게 열리지 않는 바꾸기는 그대로 됨
    assert acl_refusal(admin, fin_b, {"security_level": "B", "allowed_depts": ["FIN", "LGL"]}) is None
    assert acl_refusal(admin, fin_a, {"security_level": "B", "allowed_depts": ["FIN"]}) is None
    assert acl_refusal(admin, fin_a, {"dept_owner": "LGL"}) is None
    # 전사 관리자는 모두 됨
    assert acl_refusal(chief, fin_b, {"security_level": "B", "allowed_depts": ["FIN", "HR"]}) is None
    assert acl_refusal(chief, fin_a, {"security_level": "B", "allowed_depts": ["FIN", "HR"]}) is None


def test_approve_cannot_open_an_unseen_document_to_self():
    """검토 5 P2: review_a 와 OJT 보기만 받은 HR 시스템 관리자가 같은 B/HR 사규를 OJT 로 바꾸는 판을 승인하려 하면 막히고
    (change_a_access 검사와 구분), 반려는 되며, 전사 관리자는 승인 가능."""
    roles = policy(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["review_a"]})
    ojt_only = DocumentViewPermissions.model_validate({"rules": [
        {"who": {"roles": ["ADMIN"]}, "allowed_depts": ["own_dept"], "doc_types": ["ojt_guide"]},
    ], "hide_answers_citing_levels": []})
    admin = granted(who(person("ADMIN", "HR"), roles, ojt_only), DEFAULT_UPLOAD_REVIEW_PERMISSIONS.rules)
    chief = granted(who(person("COMPANY_ADMIN", "HR"), roles, ojt_only), DEFAULT_UPLOAD_REVIEW_PERMISSIONS.rules)
    hr_policy = doc({"security_level": "B", "allowed_depts": ["HR"]}, owner="HR")
    to_ojt = PendingVersion(doc_type="ojt_guide", security_level="B", uploaded_by=None)
    assert review_decision(admin, Action.APPROVE, hr_policy, to_ojt) == Decision(False, "role_required", audited=True)
    assert evaluate_review(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, admin, Action.APPROVE, hr_policy, to_ojt) is not None
    assert evaluate_review(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, admin, Action.REJECT, hr_policy, to_ojt) is None
    assert evaluate_review(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, chief, Action.APPROVE, hr_policy, to_ojt) is None
    # A급이어도 change_a_access 없이(review_a 만 있고 자기에게 새로 열리지 않으면) 승인이 막히지 않음
    fin_a = doc({"security_level": "A", "allowed_depts": ["FIN"]}, owner="FIN")
    stay_policy = PendingVersion(doc_type="official_policy", security_level="A", uploaded_by=None)
    assert review_decision(admin, Action.APPROVE, fin_a, stay_policy) == Decision(True)
    # 검토 6 P2: B/HR 대기 판의 문서를 A/HR 로 좁힌 경우 게시 뒤 실제 값은 A/HR 유지 → grade_a 없는 review_a 관리자의 승인이 막히지 않음
    no_a_roles = policy(ADMIN={"name": "시스템 관리자", "can": ["review_a"]})
    admin_no_a = granted(who(person("ADMIN", "HR"), no_a_roles), DEFAULT_UPLOAD_REVIEW_PERMISSIONS.rules)
    hr_a = doc({"security_level": "A", "allowed_depts": ["HR"]}, owner="HR")
    pending_b = PendingVersion(doc_type="official_policy", security_level="B", uploaded_by=None)
    assert review_decision(admin_no_a, Action.APPROVE, hr_a, pending_b) == Decision(True)
    assert evaluate_review(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, admin_no_a, Action.APPROVE, hr_a, pending_b) is None
    # 검토 7 P2: 승인 규칙에 현재 A/사규와 대기 B/OJT 가 각각 있으면 게시 뒤 조합(A/OJT)을 따로 요구하지 않고 승인 허용
    from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions

    split_rules = UploadReviewPermissions.model_validate({
        "rules": [
            {"who": {"roles": ["ADMIN"]}, "actions": ["approve", "reject"], "scope": "all",
             "doc_types": ["official_policy"], "security_levels": ["A"]},
            {"who": {"roles": ["ADMIN"]}, "actions": ["approve", "reject"], "scope": "all",
             "doc_types": ["ojt_guide"], "security_levels": ["B"]},
        ],
        "deny": [],
        "block_overwrite_pending_review": False,
    })
    split_admin = granted(who(person("ADMIN", "HR"), roles), split_rules.rules)
    pending_b_ojt = PendingVersion(doc_type="ojt_guide", security_level="B", uploaded_by=None)
    assert review_decision(split_admin, Action.APPROVE, hr_a, pending_b_ojt) == Decision(True)
    assert evaluate_review(split_rules, split_admin, Action.APPROVE, hr_a, pending_b_ojt) is None


def test_access_reviews_uses_review_gate():
    """검토 5 P3: Access.reviews 와 allowed_actions 의 검수 분기는 Gate.REVIEW 를 따름."""
    fin_b = doc({"security_level": "B", "allowed_depts": ["FIN"]}, owner="FIN")
    for roles, expected in ((DEFAULT_ROLES, False), (policy(ADMIN={"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["review_a"]}), True)):
        r = who(person("ADMIN", "HR"), roles)
        acc = Access(r, granted(r, ()), granted(r, DEFAULT_UPLOAD_REVIEW_PERMISSIONS.rules),
                     DEFAULT_UPLOAD_REVIEW_PERMISSIONS, "t-rev")
        assert acc.reviews(fin_b) is expected
        assert allowed_actions(acc, fin_b, pending=True) == (["browse"] if expected else [])


@pytest.mark.parametrize("old_key", ["admin_features", "document_workflow_policy"])
def test_moved_permission_keys_follow_new_key_permission(old_key):
    """옮긴 옛 권한 설정 이름도 새 이름의 권한(`edit_permissions`)으로 판정함."""
    editor = policy(EDITOR={"name": "권한 담당", "can": ["edit_permissions"]})
    assert [edits(role, editor, old_key) for role in ("COMPANY_ADMIN", "ADMIN", "EDITOR", "DEPT_MANAGER")] == [True, False, True, False]
