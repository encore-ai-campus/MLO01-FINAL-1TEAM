"""문서 작성 · 검수 워크플로우 정책(rag_shared.workflow_policy) 단위 시험."""
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
import yaml
from pydantic import ValidationError

from rag_shared.auth_context import AuthContext
from rag_shared.policy_settings import RETIRED_ENV, reject_retired_env
from rag_shared.policy_settings.request_limits import RequestLimitsPolicy
from rag_shared.workflow_policy import (
    DEFAULT_WORKFLOW_POLICY,
    DocumentWorkflowPolicy,
    REVIEW_REASONS,
    can_start_upload,
    can_use_upload_mode,
    capabilities_for,
    evaluate_review,
    evaluate_upload,
)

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


def _doc(dept_owner: str, doc_type: str) -> dict:
    return {"dept_owner": dept_owner, "doc_type": doc_type, "security_level": "C"}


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
    assert len(RETIRED_ENV) == 1 + 3 + 33 + 6 + 4  # 끝의 넷은 점검 주기


@pytest.mark.parametrize(("name", "moved_to"), RETIRED_ENV.items())
def test_retired_env_stops_startup_and_names_the_new_place(monkeypatch, name, moved_to):
    for retired in RETIRED_ENV:
        monkeypatch.delenv(retired, raising=False)
    reject_retired_env()
    monkeypatch.setenv(name, "")
    with pytest.raises(RuntimeError) as stopped:
        reject_retired_env()
    assert name in str(stopped.value) and moved_to in str(stopped.value)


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


def test_a_review_format_goes_to_review_whoever_uploads_it():
    """바꾼 글은 역할과 관계없이 사람이 한 번 봄. 검수 대기 판이 있으면 관리자도 입구에서 409. Markdown 은 전과 같음."""
    admin = _ctx("ADMIN", "COMMON", user_id=ADMIN_ID)
    kw = dict(mode="new_version", doc_type="official_policy", sec_level="C", dept_owner="FIN", existing_dept_owner="FIN",
              existing_doc_type="official_policy", review_formats=("pdf",))

    def decide(source_format, pending=False, policy=DEFAULT_WORKFLOW_POLICY):
        d = evaluate_upload(policy, admin, **kw, source_format=source_format, existing_has_pending_review=pending)
        return d.allowed, d.requires_review, d.http_status
    assert decide("pdf") == (True, True, 200) and decide("pdf", pending=True) == (False, True, 409)
    assert decide("md") == decide("docx") == decide("md", pending=True) == (True, False, 200)
    overwrite = DEFAULT_WORKFLOW_POLICY.model_copy(update={
        "upload": DEFAULT_WORKFLOW_POLICY.upload.model_copy(update={"block_overwrite_pending_review": False})})
    assert decide("pdf", pending=True, policy=overwrite) == (True, True, 200)


def test_evaluate_upload_default_roles_and_p1_2_guards():
    policy = DEFAULT_WORKFLOW_POLICY
    admin = _ctx("ADMIN", "COMMON", user_id=ADMIN_ID)
    mgr = _ctx("DEPT_MANAGER", "ENG", user_id=MGR_ID)
    emp = _ctx("EMPLOYEE", "ENG", user_id=EMP_ID)
    newhire = _ctx("NEW_HIRE", "ENG", user_id=NEWHIRE_ID)

    # ADMIN immediate publish (even if pending_review exists, boundary contract 4.3)
    d = evaluate_upload(
        policy, admin, mode="new_version", doc_type="ojt_guide", sec_level="A", dept_owner="FIN",
        existing_dept_owner="FIN", existing_doc_type="official_policy", existing_has_pending_review=True,
    )
    assert d.allowed and not d.requires_review

    # DEPT_MANAGER requires review; pending_review overwrite returns 409 without acl_denied
    d = evaluate_upload(
        policy, mgr, mode="new", doc_type="official_policy", sec_level="A", dept_owner="ENG",
        existing_dept_owner=None, existing_doc_type=None, existing_has_pending_review=False,
    )
    assert d.allowed and d.requires_review
    d_conflict = evaluate_upload(
        policy, mgr, mode="new_version", doc_type="official_policy", sec_level="B", dept_owner="ENG",
        existing_dept_owner="ENG", existing_doc_type="official_policy", existing_has_pending_review=True,
    )
    assert not d_conflict.allowed and (d_conflict.http_status, d_conflict.error_code, d_conflict.audit_reason) == (
        409, "CONFLICT", None
    )

    # EMPLOYEE / NEW_HIRE allowed own-dept ojt_guide B/C, blocked official_policy / A / D / other dept
    for actor in (emp, newhire):
        assert can_start_upload(policy, actor) and can_use_upload_mode(policy, actor, "new_version")
        ok = evaluate_upload(
            policy, actor, mode="new", doc_type="ojt_guide", sec_level="C", dept_owner="ENG",
            existing_dept_owner=None, existing_doc_type=None, existing_has_pending_review=False,
        )
        assert ok.allowed and ok.requires_review
        for bad_kw in (
            {"doc_type": "official_policy"},
            {"sec_level": "A"},
            {"sec_level": "D"},
            {"dept_owner": "HR"},
        ):
            kw = dict(mode="new", doc_type="ojt_guide", sec_level="C", dept_owner="ENG",
                      existing_dept_owner=None, existing_doc_type=None, existing_has_pending_review=False) | bad_kw
            denied = evaluate_upload(policy, actor, **kw)
            assert not denied.allowed and denied.http_status == 403 and denied.error_code == "ROLE_REQUIRED"

    # P1-2: EMPLOYEE downgrading existing official_policy -> ojt_guide blocked
    downgrade = evaluate_upload(
        policy, emp, mode="new_version", doc_type="ojt_guide", sec_level="C", dept_owner="ENG",
        existing_dept_owner="ENG", existing_doc_type="official_policy", existing_has_pending_review=False,
    )
    assert not downgrade.allowed and downgrade.http_status == 403

    # P1-2: non-ADMIN changing ojt_guide -> standard_template blocked by allow_doc_type_change_roles=[ADMIN]
    type_change = evaluate_upload(
        policy, emp, mode="new_version", doc_type="standard_template", sec_level="C", dept_owner="ENG",
        existing_dept_owner="ENG", existing_doc_type="ojt_guide", existing_has_pending_review=False,
    )
    assert not type_change.allowed and type_change.http_status == 403


def test_evaluate_review_self_block_precedence_and_double_doc_type():
    raw = _raw_default()
    raw["review"]["designated_reviewers"] = [
        {
            "user_id": str(MGR_ID),
            "dept_codes": ["*"],
            "doc_types": ["official_policy", "ojt_guide"],
            "can_approve": True,
            "can_reject": True,
        },
        {
            "user_id": str(EMP_ID),
            "dept_codes": ["ENG"],
            "doc_types": ["ojt_guide"],
            "can_approve": True,
            "can_reject": True,
        },
    ]
    policy = DocumentWorkflowPolicy.model_validate(raw)
    mgr = _ctx("DEPT_MANAGER", "HR", user_id=MGR_ID)
    emp = _ctx("EMPLOYEE", "ENG", user_id=EMP_ID)
    admin = _ctx("ADMIN", "COMMON", user_id=ADMIN_ID)

    # P3-2: DEPT_MANAGER also listed as designated reviewer still cannot self-approve!
    self_approve = evaluate_review(
        policy, mgr, _doc("HR", "official_policy"), uploaded_by=MGR_ID, action="approve"
    )
    assert not self_approve.allowed and self_approve.audit_reason == "self_approval_blocked"
    # Default block_self_reject_roles=[] permits self-reject (withdrawal)
    assert evaluate_review(
        policy, mgr, _doc("HR", "official_policy"), uploaded_by=MGR_ID, action="reject"
    ).allowed
    # Other uploader or uploaded_by=None allowed
    assert evaluate_review(
        policy, mgr, _doc("HR", "official_policy"), uploaded_by=None, action="approve"
    ).allowed
    assert evaluate_review(
        policy, admin, _doc("HR", "official_policy"), uploaded_by=ADMIN_ID, action="approve"
    ).allowed

    # P1-2 & P2-1: double doc_type check blocks pending_doc_type escalation/downgrade on view/approve/reject
    assert evaluate_review(
        policy, emp, _doc("ENG", "ojt_guide"), pending_doc_type="ojt_guide",
        uploaded_by=OTHER_ID, action="view",
    ).allowed
    assert evaluate_review(
        policy, emp, _doc("ENG", "ojt_guide"), pending_doc_type="ojt_guide",
        uploaded_by=OTHER_ID, action="approve",
    ).allowed
    for action in ("view", "approve", "reject"):
        dec = evaluate_review(
            policy, emp, _doc("ENG", "ojt_guide"), pending_doc_type="official_policy",
            uploaded_by=OTHER_ID, action=action,
        )
        assert not dec.allowed and dec.error_code == "ROLE_REQUIRED", action

    # P3-2: EMPLOYEE revising an existing grade-A doc with allowed sec_level=B -> 403 ROLE_REQUIRED
    d_sec = evaluate_upload(
        policy,
        emp,
        mode="new_version",
        doc_type="ojt_guide",
        sec_level="B",
        dept_owner="ENG",
        existing_dept_owner="ENG",
        existing_doc_type="ojt_guide",
        existing_sec_level="A",
        existing_has_pending_review=False,
    )
    assert not d_sec.allowed and d_sec.http_status == 403 and d_sec.error_code == "ROLE_REQUIRED" and d_sec.audit_reason == "role_required"


def test_capabilities_for_always_requires_review_intersection():
    raw = _raw_default()
    # Non-empty auto_publish_doc_types, but auto_publish_modes is empty -> always_requires_review MUST be True!
    raw["upload"]["roles"]["DEPT_MANAGER"]["auto_publish_doc_types"] = ["ojt_guide"]
    raw["upload"]["roles"]["DEPT_MANAGER"]["auto_publish_security_levels"] = ["C"]
    raw["upload"]["roles"]["DEPT_MANAGER"]["auto_publish_modes"] = []
    policy = DocumentWorkflowPolicy.model_validate(raw)

    mgr_caps = capabilities_for(policy, _ctx("DEPT_MANAGER", "HR", user_id=MGR_ID))
    assert mgr_caps["can_upload"] is True
    assert mgr_caps["always_requires_review"] is True
    assert mgr_caps["can_review"] is True
    assert mgr_caps["can_self_approve"] is False
    assert mgr_caps["own_dept_only"] is True

    admin_caps = capabilities_for(policy, _ctx("ADMIN", "COMMON", user_id=ADMIN_ID))
    assert admin_caps["always_requires_review"] is False
    assert admin_caps["own_dept_only"] is False
    assert admin_caps["can_self_approve"] is True

    anon_caps = capabilities_for(policy, _ctx(principal="anonymous"))
    assert anon_caps["can_upload"] is False and anon_caps["can_review"] is False and anon_caps["always_requires_review"] is True
