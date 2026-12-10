"""문서 작성 · 검수 워크플로우 정책(rag_shared.workflow_policy) 단위 시험."""
from datetime import UTC, datetime
from uuid import UUID

import pytest
import yaml
from pydantic import ValidationError
from yaml.constructor import ConstructorError

from rag_shared.auth_context import AuthContext
from rag_shared.workflow_policy import (
    DEFAULT_POLICY_PATH,
    DocumentWorkflowPolicy,
    POLICY_PATH_ENV,
    REVIEW_REASONS,
    can_start_upload,
    can_use_upload_mode,
    capabilities_for,
    evaluate_review,
    evaluate_upload,
    read_workflow_policy,
    startup_workflow_policy,
)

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


def _raw_default() -> dict:
    return yaml.safe_load(DEFAULT_POLICY_PATH.read_bytes())


def test_default_policy_loads_and_override_env_works(monkeypatch, tmp_path):
    default = read_workflow_policy(DEFAULT_POLICY_PATH)
    assert default.version == 1
    assert default.upload.allow_doc_type_change_roles == ("ADMIN",)
    assert default.upload.block_overwrite_pending_review is True
    assert default.upload.roles["EMPLOYEE"].allowed_modes == ("new", "new_version")
    assert default.upload.roles["NEW_HIRE"].allowed_modes == ("new", "new_version")
    assert default.review.block_self_approval_roles == ("DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
    assert default.review.block_self_reject_roles == ()
    assert REVIEW_REASONS == ("low_confidence", "sensitive_dept", "manual_review")

    custom = _raw_default()
    custom["version"] = 2
    custom["upload"]["roles"]["EMPLOYEE"]["allowed_modes"] = ["new"]
    path = tmp_path / "workflow.yaml"
    path.write_text(yaml.safe_dump(custom), encoding="utf-8")
    monkeypatch.setenv(POLICY_PATH_ENV, str(path))
    startup_workflow_policy.cache_clear()
    try:
        loaded = startup_workflow_policy()
        assert loaded.version == 2
        assert loaded.upload.roles["EMPLOYEE"].allowed_modes == ("new",)
    finally:
        startup_workflow_policy.cache_clear()


def test_unique_key_loader_rejects_duplicate_yaml_keys(tmp_path):
    bad = tmp_path / "dup.yaml"
    bad.write_text("version: 1\nversion: 2\n", encoding="utf-8")
    with pytest.raises(ConstructorError):
        read_workflow_policy(bad)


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
    for bad_depts in ([], [""], [" ENG "], ["ENG", "ENG"], ["*", "ENG"]):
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


def test_evaluate_upload_default_roles_and_p1_2_guards():
    policy = read_workflow_policy(DEFAULT_POLICY_PATH)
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
        policy, mgr, doc_dept_owner="HR", doc_type="official_policy", uploaded_by=MGR_ID, action="approve"
    )
    assert not self_approve.allowed and self_approve.audit_reason == "self_approval_blocked"
    # Default block_self_reject_roles=[] permits self-reject (withdrawal)
    assert evaluate_review(
        policy, mgr, doc_dept_owner="HR", doc_type="official_policy", uploaded_by=MGR_ID, action="reject"
    ).allowed
    # Other uploader or uploaded_by=None allowed
    assert evaluate_review(
        policy, mgr, doc_dept_owner="HR", doc_type="official_policy", uploaded_by=None, action="approve"
    ).allowed
    assert evaluate_review(
        policy, admin, doc_dept_owner="HR", doc_type="official_policy", uploaded_by=ADMIN_ID, action="approve"
    ).allowed

    # P1-2 & P2-1: double doc_type check blocks pending_doc_type escalation/downgrade on view/approve/reject
    assert evaluate_review(
        policy, emp, doc_dept_owner="ENG", doc_type="ojt_guide", pending_doc_type="ojt_guide",
        uploaded_by=OTHER_ID, action="view",
    ).allowed
    assert evaluate_review(
        policy, emp, doc_dept_owner="ENG", doc_type="ojt_guide", pending_doc_type="ojt_guide",
        uploaded_by=OTHER_ID, action="approve",
    ).allowed
    for action in ("view", "approve", "reject"):
        dec = evaluate_review(
            policy, emp, doc_dept_owner="ENG", doc_type="ojt_guide", pending_doc_type="official_policy",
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
