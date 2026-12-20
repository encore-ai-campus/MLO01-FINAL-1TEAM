"""사전 후보 내용 꼴과 같은 대상 열쇠(정책 설정화 계획 2.1). 경로 · 승인 동작은 통합 시험 test_api_ontology_candidates."""
import pytest
from pydantic import ValidationError

from rag_api.contracts.ontology import term_key
from rag_api.contracts.ontology_candidates import SOURCE_TYPES, CandidatePayload, CandidateUpdate, candidate_key

NEW, ON_CONCEPT = "ontology_candidate", "dict_candidate"


def test_candidate_key_follows_term_key_with_nfc_and_fits_target_id():
    assert candidate_key("  Ｄｅｖ 결재 ") == candidate_key("ｄｅｖ 결재")
    assert candidate_key("\u1100\u1161") == candidate_key("\uac00")  # NFD 가 = NFC 가
    assert candidate_key("공백 용어") == candidate_key("공백용어") == term_key("공백 용어")  # 표기 충돌 열쇠와 같은 규칙
    assert len(candidate_key("가" * 200)) == 128


@pytest.mark.parametrize("task_type, payload", [
    (NEW, {"op": "create", "origin": "llm", "before": {}}),  # create 는 before 없음
    (ON_CONCEPT, {"op": "update", "origin": "llm"}),  # update · revoke 는 before 필수
    (ON_CONCEPT, {"op": "revoke", "origin": "dept_manager"}),
    (ON_CONCEPT, {"op": "update", "origin": "llm", "before": {}}),  # 빈 before 는 낡은 요청 검사를 건너뜀
    (NEW, {"op": "update", "origin": "llm", "before": {"description": "d"}}),  # 작업 종류 · op 짝
    (ON_CONCEPT, {"op": "create", "origin": "llm"}),
    (None, {"op": "create", "origin": "llm"}),  # 작업 종류를 넘기지 않음
    (NEW, {"op": "delete", "origin": "llm"}),
    (NEW, {"op": "create", "origin": "admin"}),
])
def test_bad_payloads_are_rejected(task_type, payload):
    with pytest.raises(ValidationError):
        CandidatePayload.model_validate(payload, context={"task_type": task_type})


@pytest.mark.parametrize("task_type, payload", [
    (NEW, {"op": "create", "origin": "llm"}),
    (ON_CONCEPT, {"op": "revoke", "origin": "llm", "before": {"status": "approved"}}),
])
def test_good_payloads_pass(task_type, payload):
    assert CandidatePayload.model_validate(payload, context={"task_type": task_type}).op == payload["op"]


@pytest.mark.parametrize("values", [{}, {"related_doc_ids": ["D"]}, {"security_level": "B"}, {"dept_owner": "HR"},
                                    {"knowledge_pack": "base"}, {"description": None}])
def test_update_values_are_terms_synonyms_description_only(values):
    with pytest.raises(ValidationError):
        CandidateUpdate.model_validate(values)


def test_update_values_keep_only_sent_fields():
    assert CandidateUpdate.model_validate({"synonyms": ["새말"]}).model_dump(exclude_unset=True) == {"synonyms": ["새말"]}


def test_every_origin_has_a_source_type():
    assert set(SOURCE_TYPES) == set(CandidatePayload.model_fields["origin"].annotation.__args__)
    assert set(SOURCE_TYPES.values()) == {"llm_approved", "manual"}  # ontology_concept.source_type CHECK
