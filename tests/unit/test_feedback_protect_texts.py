"""신고 개인정보 함수 빼기(9경로 계획 v0.2 0.3 절): 접수 동작 그대로, 처리 메모가 같이 씀."""
import pytest

from rag_api.feedback.service import protect_texts
from rag_shared.errors import ApiError
from rag_shared.policy_settings import DEFAULTS


def test_clean_and_missing_fields_pass_through():
    assert protect_texts({"question": "연차 규정", "answer": None, "comment": None}, DEFAULTS["input_pii_policy"]) == (
        {"question": "연차 규정", "answer": None, "comment": None}, [])


def test_masked_field_warns_once():
    texts, warnings = protect_texts({"question": "질문", "comment": "연락 010-1234-5678", "note": "연락 010-0123-4567"}, DEFAULTS["input_pii_policy"])
    assert warnings == ["WARN:PII_IN_REASON"]
    assert "010-1234-5678" not in texts["comment"] and "010-0123-4567" not in texts["note"]
    assert texts["question"] == "질문"


def test_blocked_field_names_the_field():
    with pytest.raises(ApiError) as raised:
        protect_texts({"question": "질문", "resolution_note": "주민 900101-1234567"}, DEFAULTS["input_pii_policy"])
    error = raised.value
    assert (error.http_status, error.code) == (400, "VALIDATION_FAILED")
    assert error.extra == {"field": "resolution_note", "issues": ["DATA:PII_IN_REASON:resident_registration_number"]}
