"""사전 후보 내용 꼴과 같은 대상 열쇠(정책 설정화 계획 2.1). 경로 · 승인 동작은 통합 시험 test_api_ontology_candidates."""
import pytest
from pydantic import ValidationError

from rag_api.contracts.ontology_candidates import SOURCE_TYPES, CandidatePayload, candidate_key


def test_candidate_key_is_nfc_trimmed_casefolded_and_fits_target_id():
    assert candidate_key("  Ｄｅｖ 결재 ") == candidate_key("ｄｅｖ 결재")
    assert candidate_key("\u1100\u1161") == candidate_key("\uac00")  # NFD 가 = NFC 가
    assert len(candidate_key("가" * 200)) == 128


@pytest.mark.parametrize("payload", [
    {"op": "create", "origin": "llm", "before": {}},  # create 는 before 없음
    {"op": "update", "origin": "llm"},  # update · revoke 는 before 필수
    {"op": "revoke", "origin": "dept_manager"},
    {"op": "delete", "origin": "llm"},
    {"op": "create", "origin": "admin"},
])
def test_bad_payloads_are_rejected(payload):
    with pytest.raises(ValidationError):
        CandidatePayload.model_validate(payload)


def test_every_origin_has_a_source_type():
    assert set(SOURCE_TYPES) == set(CandidatePayload.model_fields["origin"].annotation.__args__)
    assert set(SOURCE_TYPES.values()) == {"llm_approved", "manual"}  # ontology_concept.source_type CHECK
