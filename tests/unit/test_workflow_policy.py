"""올리기 · 검수의 답(rag_shared.workflow_policy)과, 회사가 저장해 둔 옛 설정의 모양."""
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
import yaml
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old
from pydantic import ValidationError

from readers import default_reader
from rag_shared.auth_context import AuthContext
from rag_api.shared.config import Config
from rag_shared.policy_settings import RETIRED_ENV, reject_retired_env
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy
from rag_shared.policy.permission import Action, granted
from rag_shared.policy_settings.document_workflow_policy import DocumentWorkflowPolicy
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS
from rag_shared.workflow_policy import REVIEW_REASONS, PendingVersion, UploadAnswer, can_open_review, capabilities_for, evaluate_review, evaluate_upload

# 지운 apps/rag_shared/document_workflow_policy.yaml(0c9b6a06) 그대로. 기본값 상수가 같은 내용인지 대조
RETIRED_YAML = Path(__file__).parents[1] / "fixtures" / "retired_document_workflow_policy.yaml"

ADMIN_ID = UUID("00000000-0000-4000-8000-000000000001")
MGR_ID = UUID("00000000-0000-4000-8000-000000000002")
EMP_ID = UUID("00000000-0000-4000-8000-000000000003")
NEWHIRE_ID = UUID("00000000-0000-4000-8000-000000000004")
OTHER_ID = UUID("00000000-0000-4000-8000-000000000005")


def _ctx(role="ADMIN", dept="ENG", *, user_id=ADMIN_ID, status="ACTIVE", principal="user", extra=()):
    if principal != "user":
        return AuthContext(principal_type=principal, active_pack="it_service", snapshot_at=datetime.now(UTC))
    return AuthContext(
        principal_type="user",
        user_id=user_id,
        status=status,
        dept_code=dept,
        extra_depts=list(extra),
        role=role,
        active_pack="it_service",
        snapshot_at=datetime.now(UTC),
    )


def _doc(dept_owner="ENG", doc_type="ojt_guide", security_level="C", **more) -> dict:
    return {"dept_owner": dept_owner, "doc_type": doc_type, "security_level": security_level, "allowed_depts": ["ALL_EMP"], **more}


def _raw_default() -> dict:
    return DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")


def test_default_constant_matches_retired_yaml_without_inner_version():
    retired = yaml.safe_load(RETIRED_YAML.read_bytes())
    assert retired.pop("version") == 1  # 판은 DB system_setting.version 열 하나
    assert DocumentWorkflowPolicy.model_validate(retired) == DEFAULT_WORKFLOW_POLICY
    with pytest.raises(ValidationError):
        DocumentWorkflowPolicy.model_validate({**_raw_default(), "version": 1})


def test_old_request_limit_and_history_names_are_all_retired():
    """옛 `request` 묶음 39개 + 답변 설정 셋. document_query_max_chars 는 설정에서 처음 생긴 이름."""
    names = {name.upper() for name in RequestLimitsPolicy.model_fields}
    assert names - RETIRED_ENV.keys() == {"DOCUMENT_QUERY_MAX_CHARS"}
    assert len(RETIRED_ENV) == 1 + 3 + 33 + 6 + 4 + 1 + 7 + 20 + 3 + 2  # 점검 주기 넷, 흐름도의 경로 막기, 근거 판정 일곱, 검색 스물, 팩 전환 셋, 없앤 기능 둘


@pytest.mark.parametrize(("name", "moved_to"), RETIRED_ENV.items())
def test_retired_env_stops_startup_and_names_the_new_place(monkeypatch, name, moved_to):
    for retired in RETIRED_ENV:
        monkeypatch.delenv(retired, raising=False)
    reject_retired_env()
    monkeypatch.setenv(name, "")
    with pytest.raises(RuntimeError) as stopped:
        reject_retired_env()
    assert name in str(stopped.value) and moved_to in str(stopped.value)


def test_the_switch_that_let_a_workflow_pass_through_hidden_documents_is_gone(monkeypatch):
    """25차 63줄 "전원 통과 강제". 켠 값이든 끈 값이든 남아 있으면 시작하지 않음."""
    assert "graph_path_acl_enabled" not in Config.__dataclass_fields__
    for value in ("false", "true"):
        monkeypatch.setenv("GRAPH_PATH_ACL_ENABLED", value)
        with pytest.raises(RuntimeError, match="GRAPH_PATH_ACL_ENABLED"):
            reject_retired_env()


def test_default_policy_values():
    default = DEFAULT_WORKFLOW_POLICY
    assert default.upload.allow_doc_type_change_roles == ("ADMIN",)
    assert default.upload.block_overwrite_pending_review is True
    assert default.upload.roles["EMPLOYEE"].allowed_modes == ("new", "new_version")
    assert default.upload.roles["NEW_HIRE"].allowed_modes == ("new", "new_version")
    assert default.review.block_self_approval_roles == ("DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
    assert default.review.block_self_reject_roles == ()
    assert REVIEW_REASONS == ("low_confidence", "sensitive_dept", "manual_review")

    custom = _raw_default()
    custom["upload"]["roles"]["EMPLOYEE"]["allowed_modes"] = ["new"]
    assert DocumentWorkflowPolicy.model_validate(custom).upload.roles["EMPLOYEE"].allowed_modes == ("new",)


def test_schema_validation_enforces_all_invariants():
    # extra="forbid"
    data = _raw_default()
    data["unexpected"] = True
    with pytest.raises(ValidationError):
        DocumentWorkflowPolicy.model_validate(data)

    # missing role in upload.roles
    data = _raw_default()
    del data["upload"]["roles"]["NEW_HIRE"]
    with pytest.raises(ValidationError):
        DocumentWorkflowPolicy.model_validate(data)

    # auto_publish not subset of allowed
    data = _raw_default()
    data["upload"]["roles"]["EMPLOYEE"]["auto_publish_doc_types"] = ["official_policy"]
    with pytest.raises(ValidationError):
        DocumentWorkflowPolicy.model_validate(data)

    # disabled role with non-empty auto_publish
    data = _raw_default()
    data["upload"]["roles"]["NEW_HIRE"]["enabled"] = False
    data["upload"]["roles"]["NEW_HIRE"]["auto_publish_modes"] = ["new"]
    with pytest.raises(ValidationError):
        DocumentWorkflowPolicy.model_validate(data)

    # designated_reviewers dept_codes invariants
    for bad_depts in ([], [""], [" ENG "], ["ENG", "ENG"], ["*", "ENG"], ["E" * 33], ["EN\x00G"]):
        data = _raw_default()
        data["review"]["designated_reviewers"] = [
            {
                "user_id": str(EMP_ID),
                "dept_codes": bad_depts,
                "doc_types": ["ojt_guide"],
                "can_approve": True,
                "can_reject": True,
            }
        ]
        with pytest.raises(ValidationError):
            DocumentWorkflowPolicy.model_validate(data)

    # designated_reviewers must allow approve or reject
    data = _raw_default()
    data["review"]["designated_reviewers"] = [
        {
            "user_id": str(EMP_ID),
            "dept_codes": ["ENG"],
            "doc_types": ["ojt_guide"],
            "can_approve": False,
            "can_reject": False,
        }
    ]
    with pytest.raises(ValidationError):
        DocumentWorkflowPolicy.model_validate(data)


REVIEW = UploadAnswer(None, requires_review=True)
DIRECT = UploadAnswer(None)
WAITING = UploadAnswer(None, requires_review=True, waiting=True)
NO_RULE, OTHER_DEPT = UploadAnswer("role_required"), UploadAnswer("dept_forbidden")


def _upload(policy, ctx, new, now=None) -> UploadAnswer:
    return evaluate_upload(policy, granted(default_reader(ctx), policy.rules), new, now)


def test_a_waiting_version_stops_only_those_whose_uploads_are_reviewed():
    """검수가 켜진 사람은 검수 대기 판이 있으면 입구에서 막히고, 꺼진 사람은 지나감."""
    admin, doc, waiting = _ctx("ADMIN", "COMMON"), _doc("FIN"), _doc("FIN", has_pending_review=True)
    policy = DEFAULT_UPLOAD_REVIEW_PERMISSIONS
    assert _upload(policy, admin, doc, doc) == REVIEW and _upload(policy, admin, doc, waiting) == WAITING
    off = read_old(_raw_default())  # 시스템 관리자의 검수가 꺼진 옛 기본값
    assert _upload(off, admin, doc, doc) == _upload(off, admin, doc, waiting) == DIRECT  # 바로 게시는 대기 판이 있어도 됨(경계 계약 4.3)
    overwrite = policy.model_copy(update={"block_overwrite_pending_review": False})
    assert _upload(overwrite, admin, doc, waiting) == REVIEW


def test_the_default_rules_answer_uploads():
    policy = DEFAULT_UPLOAD_REVIEW_PERMISSIONS
    mgr, emp, newhire = _ctx("DEPT_MANAGER", user_id=MGR_ID), _ctx("EMPLOYEE", user_id=EMP_ID), _ctx("NEW_HIRE", user_id=NEWHIRE_ID)
    assert _upload(policy, _ctx("ADMIN", "COMMON"), _doc("FIN", "official_policy", "A") | {"allowed_depts": ["FIN"]}) == REVIEW  # 자기가 못 읽을 A급도 새로 올림
    assert _upload(policy, mgr, _doc("ENG", "official_policy", "A")) == REVIEW
    sop = _doc("ENG", "official_policy", "B")
    assert _upload(policy, mgr, sop, {**sop, "has_pending_review": True}) == WAITING
    for actor in (emp, newhire):
        assert _upload(policy, actor, _doc()) == _upload(policy, actor, _doc(), _doc()) == REVIEW
        for bad in ({"doc_type": "official_policy"}, {"security_level": "A"}, {"security_level": "D"}):
            assert _upload(policy, actor, _doc(**bad)) == _upload(policy, actor, _doc(**{"dept_owner": "HR"} | bad)) == NO_RULE
        assert _upload(policy, actor, _doc("HR")) == _upload(policy, actor, _doc("HR"), _doc("HR")) == OTHER_DEPT
    # 지금 문서와 새 판을 둘 다 봄: 사규를 OJT 로 바꾸거나, A급을 B급으로 적어 올리지 못함
    for now in (_doc(doc_type="official_policy"), _doc(doc_type="standard_template")):
        assert _upload(policy, emp, _doc(security_level="B"), now) == NO_RULE
    assert _upload(policy, emp, _doc(security_level="B"), _doc(security_level="A", allowed_depts=["ENG"])) == UploadAnswer("grade_a_denied", hidden=True)  # 자기 부서 것도 못 봄


def test_a_new_version_of_a_hidden_document_is_told_apart_from_a_missing_rule():
    """이 함수만 부르는 쪽(사규 빌더)이 403 으로 답해 숨길 문서가 있음을 알리지 않게. 규칙이 있든 없든 전사 관리자든 같음."""
    hidden = {**_doc("FIN", "official_policy", "A"), "allowed_depts": ["HR"]}
    for ctx in (_ctx("ADMIN", "COMMON"), _ctx("DEPT_MANAGER", "FIN"), _ctx("EMPLOYEE", "FIN")):
        for kind in ("official_policy", "ojt_guide"):
            assert _upload(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, ctx, {**hidden, "doc_type": kind}, hidden) == UploadAnswer("grade_a_denied", hidden=True)
    assert _upload(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, _ctx("ADMIN", "COMMON"), hidden) == REVIEW  # 새 문서에는 숨길 것이 없음


def test_nobody_but_the_company_administrator_publishes_or_approves_their_own_by_default():
    """기본값: 시스템 관리자의 것도 다른 사람이 봄. 자기 것은 승인하지 못하고 반려는 됨. 전사 관리자는 바로 게시하고 자기 것도 승인함."""
    policy, doc = DEFAULT_UPLOAD_REVIEW_PERMISSIONS, _doc("ENG", "official_policy")

    def approves(ctx, by, action=Action.APPROVE):
        return evaluate_review(policy, granted(default_reader(ctx), policy.review_rules), action, doc, PendingVersion("official_policy", "C", by))
    admin, mgr, company_admin = _ctx("ADMIN", "COMMON"), _ctx("DEPT_MANAGER", user_id=MGR_ID), _ctx("COMPANY_ADMIN", "COMMON", user_id=OTHER_ID)
    assert _upload(policy, admin, doc) == _upload(policy, admin, doc, doc) == _upload(policy, mgr, doc) == REVIEW
    assert _upload(policy, company_admin, doc) == _upload(policy, company_admin, doc, doc | {"has_pending_review": True}) == DIRECT
    assert approves(admin, ADMIN_ID) == approves(mgr, MGR_ID) == "본인이 올린 문서는 직접 승인할 수 없습니다."
    assert approves(admin, ADMIN_ID, Action.REJECT) is approves(mgr, ADMIN_ID) is approves(admin, MGR_ID) is approves(company_admin, OTHER_ID) is None


def test_the_review_of_the_company_administrator_can_be_turned_on():
    """켜도 자기 것을 스스로 승인할 수 있고, 그것까지 막으려면 같은 자리에 `approve` 를 적음."""
    company_admin, doc = _ctx("COMPANY_ADMIN", "COMMON", user_id=OTHER_ID), _doc("ENG", "official_policy")
    for actions, said in ((["publish_new", "publish_version"], None), (["publish_new", "publish_version", "approve"], "본인이 올린 문서는 직접 승인할 수 없습니다.")):
        raw = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_dump(mode="json")
        raw["deny"].append({"who": {"roles": ["COMPANY_ADMIN"]}, "actions": actions, "when": "uploaded_by_me"})
        policy = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_validate(raw)
        assert _upload(policy, company_admin, doc) == _upload(policy, company_admin, doc, doc) == REVIEW and _upload(policy, company_admin, doc, doc | {"has_pending_review": True}) == WAITING
        reviews = granted(default_reader(company_admin), policy.review_rules)
        assert evaluate_review(policy, reviews, Action.APPROVE, doc, PendingVersion("official_policy", "C", OTHER_ID)) == said
        assert evaluate_review(policy, reviews, Action.APPROVE, doc, PendingVersion("official_policy", "C", MGR_ID)) is None
        assert capabilities_for(policy, default_reader(company_admin))["can_self_approve"] is (said is None)


def _direct_ojt() -> dict:
    """OJT 만 바로 게시하고, 종류도 바꿀 수 있는 부서 관리자."""
    raw = _raw_default()
    raw["upload"]["allow_doc_type_change_roles"] = ["ADMIN", "DEPT_MANAGER"]
    raw["upload"]["roles"]["DEPT_MANAGER"] |= {"auto_publish_doc_types": ["ojt_guide"], "auto_publish_security_levels": ["C"], "auto_publish_modes": ["new", "new_version"]}
    return raw


def test_changing_the_type_of_a_published_document_no_longer_skips_the_review():
    """게시 중인 사규를 OJT 로 바꾸며 올리면 옛 설정은 검수 없이 게시했음. 이제 검수로 가고, 검수를 기다리는 판이 이미 있으면 막힘."""
    policy, mgr = read_old(_direct_ojt()), _ctx("DEPT_MANAGER", user_id=MGR_ID)
    sop, ojt = _doc(doc_type="official_policy"), _doc()
    assert _upload(policy, mgr, ojt) == _upload(policy, mgr, ojt, ojt) == DIRECT
    assert _upload(policy, mgr, ojt, sop) == REVIEW
    assert _upload(policy, mgr, ojt, sop | {"has_pending_review": True}) == WAITING


def test_reviews_ask_both_versions_and_bans_win():
    raw = _raw_default()
    raw["review"]["designated_reviewers"] = [
        {"user_id": str(MGR_ID), "dept_codes": ["*"], "doc_types": ["official_policy", "ojt_guide"], "can_approve": True, "can_reject": True},
        {"user_id": str(EMP_ID), "dept_codes": ["ENG"], "doc_types": ["ojt_guide"], "can_approve": True, "can_reject": True}]
    policy = read_old(raw)

    def ask(ctx, action, doc, kind=None, level="C", by=OTHER_ID):
        return evaluate_review(policy, granted(default_reader(ctx), policy.review_rules), action, doc, PendingVersion(kind or doc["doc_type"], level, by))
    mgr, emp, admin = _ctx("DEPT_MANAGER", "HR", user_id=MGR_ID), _ctx("EMPLOYEE", user_id=EMP_ID), _ctx("ADMIN", "COMMON")
    sop = _doc("HR", "official_policy")
    assert ask(mgr, Action.APPROVE, sop, by=MGR_ID) == "본인이 올린 문서는 직접 승인할 수 없습니다."  # 이름으로 지정돼 있어도
    assert ask(mgr, Action.REJECT, sop, by=MGR_ID) is None and ask(mgr, Action.APPROVE, sop, by=None) is None
    assert ask(admin, Action.APPROVE, sop, by=ADMIN_ID) is None
    reviewer = granted(default_reader(emp), policy.review_rules)
    assert can_open_review(reviewer, _doc(), PendingVersion("ojt_guide", "C", EMP_ID))  # 자기가 올린 것도 봄
    assert not can_open_review(reviewer, _doc(), PendingVersion("official_policy", "C", OTHER_ID))
    for action in (Action.APPROVE, Action.REJECT):
        assert ask(emp, action, _doc()) is None and ask(emp, action, _doc(), "official_policy") == "이 일을 할 권한이 없습니다."


def test_a_reviewer_of_low_grades_does_not_open_a_pending_version_of_a_higher_one():
    policy = DEFAULT_UPLOAD_REVIEW_PERMISSIONS.model_validate({"rules": [
        {"who": {"roles": ["EMPLOYEE"]}, "scope": "all", "security_levels": ["C", "D"], "actions": ["approve", "reject"]}], "deny": [], "block_overwrite_pending_review": True})
    reviewer = granted(default_reader(_ctx("EMPLOYEE")), policy.review_rules)
    assert can_open_review(reviewer, _doc(), PendingVersion("ojt_guide", "C", None)) and not can_open_review(reviewer, _doc(), PendingVersion("ojt_guide", "B", None))
    assert evaluate_review(policy, reviewer, Action.APPROVE, _doc(), PendingVersion("ojt_guide", "B", None)) is not None


def test_the_screen_is_told_what_the_rules_open():
    raw = _raw_default()
    raw["upload"]["roles"]["DEPT_MANAGER"] |= {"auto_publish_doc_types": ["ojt_guide"], "auto_publish_security_levels": ["C"]}  # 방식을 안 적어 듣지 않음
    policy = read_old(raw)
    keys = ("can_upload", "always_requires_review", "can_review", "can_self_approve", "own_dept_only")
    seen = [[capabilities_for(policy, default_reader(ctx))[key] for key in keys] for ctx in (_ctx("DEPT_MANAGER", "HR"), _ctx("ADMIN", "COMMON"), _ctx(principal="anonymous"))]
    assert seen == [[True, True, True, False, True], [True, False, True, True, False], [False, True, False, False, True]]
