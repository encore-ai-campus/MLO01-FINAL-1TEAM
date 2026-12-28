"""올리기 · 검수 규칙의 모양(`upload_review_permissions`)과, 옛 `document_workflow_policy` 를 바꿔 읽는 것."""
import pytest
from company_rules import COMPANIES
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY
from pydantic import ValidationError
from test_protection import person

from readers import default_reader
from rag_shared.policy.permission import Action, Decision, decide, granted, only_dept_missing
from rag_shared.policy_settings.document_workflow_policy import DocumentWorkflowPolicy
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS, NEEDS, UploadReviewPermissions, from_workflow_policy

KINDS = ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"]
USER = "00000000-0000-4000-8000-0000000000aa"


def whole(*rules: dict, **changes) -> dict:
    return {"rules": [{"scope": "all", **rule} for rule in rules], "deny": [], "block_overwrite_pending_review": True} | changes


def written(value: UploadReviewPermissions) -> dict:
    """안 적은 칸을 뺀 모양."""
    return value.model_dump(mode="json", exclude_defaults=True)


# --- 저장할 수 있는 값 ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("action", "upload"), NEEDS.items())
def test_publishing_and_changing_the_type_need_the_upload_in_the_same_rule(action, upload):
    who = {"roles": ["EMPLOYEE"]}
    for actions in ([action], [action, "approve"], [action, *({"upload_new", "upload_version"} - {upload})]):
        with pytest.raises(ValidationError, match=f"{action} needs {upload}"):
            UploadReviewPermissions.model_validate(whole({"who": who, "actions": [upload]}, {"who": who, "actions": actions}))
    formats = {"formats": ["md"]} if action.startswith("publish") else {}
    assert UploadReviewPermissions.model_validate(whole({"who": who, "actions": [action, upload], **formats})).rules[0].actions == (action, upload)


def test_a_rule_meant_only_to_publish_does_not_open_uploading():
    """"누가 올리든 OJT 는 바로 게시"를 바로 게시만으로 적음. 채워 받으면 재무팀 직원이 게시 중인 인사팀 문서를 검수 없이 바꾸게 됨."""
    default = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json")
    rule = {"who": {"roles": ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]}, "scope": "all", "doc_types": ["ojt_guide"], "formats": ["md"],
            "actions": ["publish_new", "publish_version"]}
    with pytest.raises(ValidationError, match="publish_new needs upload_new"):
        UploadReviewPermissions.model_validate(default | {"rules": [*default["rules"], rule]})


@pytest.mark.parametrize("raw", [
    *({k: v for k, v in whole().items() if k != name} for name in whole()), whole(typo=1), whole(block_overwrite_pending_review="true"), whole(block_overwrite_pending_review=1),
    whole({"who": {"roles": ["ADMIN"]}, "actions": ["browse"]}), whole({"who": {"roles": ["ADMIN"]}, "actions": []}), whole({"who": {"roles": []}, "actions": ["approve"]}),
    *(whole(deny=[{"who": {"roles": ["ADMIN"]}, "actions": ["approve"], "when": "uploaded_by_me"} | change]) for change in (
        {"when": "always"}, {"when": None}, {"actions": []}, {"actions": ["upload_new"]}, {"who": {}}, {"scope": "all"})),
    whole(deny=[{"who": {"roles": ["ADMIN"]}, "actions": ["approve"]}])])
def test_wrong_values_are_refused(raw):
    with pytest.raises(ValidationError):
        UploadReviewPermissions.model_validate(raw)


@pytest.mark.parametrize(("rule", "why"), [
    ({"actions": ["upload_new", "publish_new"]}, "formats is required"), ({"actions": ["upload_version", "publish_version"]}, "formats is required"),
    ({"actions": ["approve"], "formats": ["md"]}, "formats is not allowed"), ({"actions": ["upload_new", "reject"], "formats": ["md"]}, "formats is not allowed"),
    ({"actions": ["upload_new", "publish_new", "approve"], "formats": ["md"]}, "formats is not allowed"),
    *(({"actions": ["upload_new"], "formats": wrong}, "formats") for wrong in ([], ["md", "md"], ["hwp"], ["*"], "md", None))])
def test_the_format_is_written_where_it_counts_and_nowhere_else(rule, why):
    with pytest.raises(ValidationError, match=why):
        UploadReviewPermissions.model_validate(whole({"who": {"roles": ["ADMIN"]}, **rule}))


@pytest.mark.parametrize("name", COMPANIES)
def test_what_was_read_can_be_saved_and_says_only_what_was_written(name):
    """적지 않은 `formats` 를 조회 때 채워 돌려주면 검수하는 줄이 든 설정을 다시 저장하지 못함."""
    raw = COMPANIES[name]
    read = UploadReviewPermissions.model_validate(raw).model_dump(mode="json")
    assert read == raw and UploadReviewPermissions.model_validate(read).model_dump(mode="json") == raw
    assert all(("formats" in rule) >= bool({"publish_new", "publish_version"} & {*rule["actions"]}) for rule in read["rules"])
    assert not any("formats" in rule and {"approve", "reject"} & {*rule["actions"]} for rule in read["rules"])


def test_nobody_may_be_allowed_anything():
    assert UploadReviewPermissions.model_validate(whole()).review_rules == ()


def test_only_reviewing_rules_open_the_review_screen():
    value = UploadReviewPermissions.model_validate(whole(*({"who": {"roles": ["EMPLOYEE"]}, "actions": actions} for actions in (
        ["upload_new"], ["approve"], ["upload_new", "upload_version"], ["upload_new", "reject"]))))
    assert [rule.actions for rule in value.review_rules] == [("approve",), ("upload_new", "reject")]


# --- 판정에 더한 것 ------------------------------------------------------------------------------------------------

def test_a_new_document_has_nothing_to_hide_but_a_new_version_does():
    """다른 부서만 읽을 A급을 새로 올리는 것은 되고, 있는 소속 밖 A급의 새 판은 규칙과 상관없이 숨김."""
    admin = granted(default_reader(person("ADMIN", "FIN")), DEFAULT_UPLOAD_REVIEW_PERMISSIONS.rules)
    doc = {"dept_owner": "HR", "doc_type": "official_policy", "security_level": "A", "allowed_depts": ["HR"]}
    then = {"doc_type": "official_policy", "security_level": "A"}
    for action in (Action.UPLOAD_NEW, Action.PUBLISH_NEW):
        assert decide(admin, action, doc) == Decision(True)
    for action in (Action.UPLOAD_VERSION, Action.PUBLISH_VERSION, Action.CHANGE_DOC_TYPE):
        assert decide(admin, action, doc, then) == Decision(False, "grade_a_denied", hidden=True)
    assert decide(admin, Action.APPROVE, doc, then).allowed  # 검수 내용은 전사 관리자가 지나감


def test_a_manager_still_uploads_grade_a_of_the_own_department():
    """값을 넘겨야 하는 행위라고 해서 A급이 전사 관리자만의 일이 되지 않음."""
    manager = granted(default_reader(person("DEPT_MANAGER", "FIN")), DEFAULT_UPLOAD_REVIEW_PERMISSIONS.rules)
    doc = {"dept_owner": "FIN", "doc_type": "official_policy", "security_level": "A", "allowed_depts": ["FIN"]}
    for action in (Action.UPLOAD_VERSION, Action.APPROVE):
        assert decide(manager, action, doc, {"doc_type": "ojt_guide", "security_level": "A"}).allowed


def test_the_department_is_the_reason_only_when_everything_else_fits():
    g = granted(default_reader(person("EMPLOYEE", "FIN")), DEFAULT_UPLOAD_REVIEW_PERMISSIONS.rules)
    hr = {"dept_owner": "HR", "doc_type": "ojt_guide", "security_level": "C", "allowed_depts": ["ALL_EMP"]}
    assert only_dept_missing(g, Action.UPLOAD_VERSION, hr, {"doc_type": "ojt_guide"})
    assert not only_dept_missing(g, Action.UPLOAD_VERSION, hr, {"doc_type": "official_policy"})
    assert not only_dept_missing(g, Action.UPLOAD_VERSION, hr | {"doc_type": "official_policy"}, {"doc_type": "ojt_guide"})
    assert not only_dept_missing(g, Action.UPLOAD_VERSION, hr | {"security_level": "A"}, {})
    assert not only_dept_missing(g, Action.CHANGE_DOC_TYPE, hr, {})


# --- 옛 설정을 바꿔 읽기 --------------------------------------------------------------------------------------------

def old(**changes) -> UploadReviewPermissions:
    raw = {"upload": {"roles": {role: {"enabled": False} for role in ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")}}, "review": {"roles": {}, "block_self_approval_roles": []}}
    raw["upload"] |= changes.get("upload", {})
    raw["upload"]["roles"] |= changes.get("roles", {})
    raw["review"] |= changes.get("review", {})
    return from_workflow_policy(DocumentWorkflowPolicy.model_validate(raw))


def test_an_old_setting_that_opened_nothing_opens_nothing():
    assert written(old()) == {"rules": [], "deny": [], "block_overwrite_pending_review": True}


def test_each_old_item_becomes_the_same_words_in_a_rule():
    role = {"enabled": True, "allowed_doc_types": ["ojt_guide", "standard_template"], "allowed_security_levels": ["C", "B"], "allowed_modes": ["new_version", "new"],
            "auto_publish_doc_types": ["ojt_guide"], "auto_publish_security_levels": ["C"], "auto_publish_modes": ["new"]}
    row = {"who": {"roles": ["EMPLOYEE"]}, "scope": "own_dept"}
    uploads = {**row, "doc_types": ["ojt_guide", "standard_template"], "security_levels": ["C", "B"], "actions": ["upload_version", "upload_new"]}
    direct = {**row, "doc_types": ["ojt_guide"], "security_levels": ["C"], "formats": ["md"], "actions": ["upload_new", "publish_new"]}
    assert written(old(roles={"EMPLOYEE": role}))["rules"] == [uploads, direct]
    changing = written(old(roles={"EMPLOYEE": role}, upload={"allow_doc_type_change_roles": ["EMPLOYEE"], "non_admin_own_dept_only": False, "block_overwrite_pending_review": False}))
    assert changing["rules"] == [uploads | {"scope": "all", "actions": ["upload_version", "upload_new", "change_doc_type"]}, direct | {"scope": "all"}]
    assert changing["block_overwrite_pending_review"] is False
    only_new = role | {"allowed_modes": ["new"]}
    assert written(old(roles={"EMPLOYEE": only_new}, upload={"allow_doc_type_change_roles": ["EMPLOYEE"]}))["rules"][0]["actions"] == ["upload_new"]
    assert written(old(roles={"ADMIN": role}))["rules"][0]["scope"] == "all"  # 자기 부서 제한은 전사 관리자를 빼고였음


@pytest.mark.parametrize("empty", ["allowed_doc_types", "allowed_security_levels", "allowed_modes"])
def test_a_role_with_nothing_to_upload_gets_no_rule(empty):
    role = {"enabled": True, "allowed_doc_types": KINDS, "allowed_security_levels": ["C"], "allowed_modes": ["new"]} | {empty: []}
    assert old(roles={"EMPLOYEE": role}).rules == ()


@pytest.mark.parametrize("empty", ["auto_publish_doc_types", "auto_publish_security_levels", "auto_publish_modes"])
def test_a_half_written_direct_publishing_stays_a_review(empty):
    role = {"enabled": True, "allowed_doc_types": KINDS, "allowed_security_levels": ["C"], "allowed_modes": ["new"],
            "auto_publish_doc_types": KINDS, "auto_publish_security_levels": ["C"], "auto_publish_modes": ["new"]} | {empty: []}
    assert [rule.actions for rule in old(roles={"EMPLOYEE": role}).rules] == [("upload_new",)]


def test_reviewers_and_bans_are_kept():
    review = {"roles": {"DEPT_MANAGER": {"scope": "own_dept", "doc_types": ["ojt_guide"], "can_approve": True, "can_reject": False}},
              "designated_reviewers": [{"user_id": USER.replace("-", "").upper(), "dept_codes": codes, "doc_types": KINDS, "can_approve": False, "can_reject": True}
                                       for codes in (["*"], ["FIN", "LGL"], ["own_dept", "HR"], ["all"])],
              "block_self_approval_roles": ["ADMIN"], "block_self_reject_roles": ["EMPLOYEE", "NEW_HIRE"]}
    got = old(review=review)
    picked = {"roles": ["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"], "users": [USER]}
    levels = {"security_levels": ["A", "B", "C", "D"]}
    assert got == UploadReviewPermissions.model_validate(whole(
        {"who": {"roles": ["DEPT_MANAGER"]}, "scope": "own_dept", "doc_types": ["ojt_guide"], **levels, "actions": ["approve"]},
        *({"who": picked, "scope": scope, "doc_types": KINDS, **levels, "actions": ["reject"]} for scope in ("all", ["FIN", "LGL"], ["HR"])),  # 부서가 아닌 말만 있던 줄은 빠짐
        deny=[{"who": {"roles": ["ADMIN"]}, "actions": ["approve"], "when": "uploaded_by_me"}, {"who": {"roles": ["EMPLOYEE", "NEW_HIRE"]}, "actions": ["reject"], "when": "uploaded_by_me"}]))
    assert got.review_rules == got.rules


def test_the_read_value_can_be_saved_as_it_is():
    """관리자는 조회한 값에서 고쳐 저장함."""
    got = from_workflow_policy(DEFAULT_WORKFLOW_POLICY)
    assert UploadReviewPermissions.model_validate_json(got.model_dump_json()) == got
