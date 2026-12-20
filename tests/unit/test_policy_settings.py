"""정책 키 등록부 · 키별 모델(정책 설정화 계획 0.1 · 1.1 · 1.2): 기본값 = 지금 동작, 바꾼 값 받기, ① 을 넓히는 값 거부."""
import pytest
from pydantic import ValidationError

from rag_shared.cleanse import LABELS, PII_BLOCK
from rag_shared.policy_settings import DEFAULTS, KEYS, parse_setting


def test_registry_lists_five_optional_keys_with_defaults():
    assert list(KEYS) == ["document_workflow_policy", "admin_features", "feedback_policy", "input_pii_policy",
                          "ontology_policy"]
    assert set(DEFAULTS) == set(KEYS)
    for key, model in KEYS.items():
        assert isinstance(DEFAULTS[key], model)
        assert parse_setting(key, DEFAULTS[key].model_dump(mode="json")) == DEFAULTS[key]


def test_defaults_match_current_behavior():
    features = DEFAULTS["admin_features"]
    assert features.audit_logs.roles == ("ADMIN",) and features.ontology.roles == ("ADMIN",)
    assert {r: rule.scope for r, rule in features.feedback_review.roles.items()} == {"ADMIN": "all", "DEPT_MANAGER": "own_dept"}
    assert features.golden_export.roles == ("ADMIN",)
    feedback = DEFAULTS["feedback_policy"]
    assert feedback.transitions == {"open": ("in_review", "resolved", "dismissed"), "in_review": ("resolved", "dismissed")}
    assert feedback.final_states == ("resolved", "dismissed") and feedback.golden_export_levels == ("C", "D")
    pii = DEFAULTS["input_pii_policy"]
    assert set(pii.block_types) == PII_BLOCK and set(pii.mask_types) == {"phone_number", "salary"}
    onto = DEFAULTS["ontology_policy"]
    assert (onto.create_defaults.term_type, onto.create_defaults.security_level) == ("jargon", "C")
    assert onto.change_requests.enabled is True and onto.change_requests.roles == ("DEPT_MANAGER",)


@pytest.mark.parametrize("key, value", [
    ("admin_features", {"audit_logs": {"roles": []}, "golden_export": {"roles": ["ADMIN", "DEPT_MANAGER"]},
                        "feedback_review": {"roles": {"ADMIN": {"scope": "all"}, "EMPLOYEE": {"scope": "own_dept"}}}}),
    ("feedback_policy", {"transitions": {"open": ["resolved"]}, "final_states": ["resolved"], "golden_export_levels": ["D"]}),
    ("input_pii_policy", {"block_types": [*sorted(PII_BLOCK), "phone_number"], "mask_types": ["salary"]}),
    ("ontology_policy", {"create_defaults": {"term_type": "policy", "security_level": "D"},
                         "change_requests": {"enabled": False, "roles": []}}),
])
def test_changed_values_are_accepted(key, value):
    assert parse_setting(key, value) != DEFAULTS[key]


@pytest.mark.parametrize("key, value", [
    # 1.2 저장 거부 넷
    ("admin_features", {"audit_logs": {"roles": ["DEPT_MANAGER"]}}),
    ("admin_features", {"ontology": {"roles": ["ADMIN", "DEPT_MANAGER"]}}),
    ("admin_features", {"feedback_review": {"roles": {"EMPLOYEE": {"scope": "all"}}}}),
    ("admin_features", {"feedback_review": {"roles": {"ADMIN": {"scope": "all"}, "NEW_HIRE": {"scope": "all"}}}}),
    ("admin_features", {"golden_export": {"roles": ["ADMIN", "ADMIN"]}}),
    ("admin_features", {"unknown": {}}),
    # 1.1 C8 · C9
    ("feedback_policy", {"transitions": {"in_review": ["resolved"]}}),
    ("feedback_policy", {"transitions": {"open": ["resolved"], "resolved": ["open"]}}),
    ("feedback_policy", {"transitions": {"open": ["in_review"]}, "final_states": ["resolved"]}),
    ("feedback_policy", {"transitions": {"open": ["closed"]}}),
    ("feedback_policy", {"golden_export_levels": ["B", "C"]}),
    ("feedback_policy", {"golden_export_levels": []}),
    # 1.1 C5 · D2
    ("input_pii_policy", {"block_types": sorted(PII_BLOCK - {"card_number"}), "mask_types": ["card_number", "phone_number", "salary"]}),
    ("input_pii_policy", {"mask_types": ["phone_number"]}),
    ("input_pii_policy", {"mask_types": ["phone_number", "salary", "account_number"]}),
    ("input_pii_policy", {"mask_types": ["phone_number", "salary", "email"]}),
    # 1.1 C11
    ("ontology_policy", {"create_defaults": {"term_type": "slang"}}),
    ("ontology_policy", {"create_defaults": {"security_level": "B"}}),
    ("ontology_policy", {"change_requests": {"enabled": "yes"}}),
])
def test_values_that_widen_or_break_the_rules_are_rejected(key, value):
    with pytest.raises(ValidationError):
        parse_setting(key, value)


def test_parse_accepts_db_json_text_and_rejects_unknown_key():
    assert parse_setting("ontology_policy", '{"create_defaults": {"term_type": "form"}}').create_defaults.term_type == "form"
    with pytest.raises(KeyError):
        parse_setting("active_packs", {})
    assert set(LABELS) == set(DEFAULTS["input_pii_policy"].block_types) | set(DEFAULTS["input_pii_policy"].mask_types)
