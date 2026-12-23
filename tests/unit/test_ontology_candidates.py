"""사전 후보 내용 꼴과 같은 대상 열쇠(정책 설정화 계획 2.1). 경로 · 승인 동작은 통합 시험 test_api_ontology_candidates."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID

import pytest
from asgi_client import request
from pydantic import ValidationError

from rag_api.adapters.rest.admin_ontology_candidates import require_candidate_page
from rag_api.contracts.ontology import term_key
from rag_api.contracts.ontology_candidates import SOURCE_TYPES, CandidatePayload, CandidateUpdate, candidate_key
from rag_api.main import create_app
from rag_api.ontology_requests.routes import require_requester
from rag_shared.auth_context import AuthContext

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


class Pool:
    """빈 목록을 돌려주고 연결 수를 셈."""

    def __init__(self):
        self.acquired = 0

    @asynccontextmanager
    async def acquire(self):
        self.acquired += 1
        yield self

    async def fetch(self, *args):
        return []


@pytest.mark.parametrize("path", ["/admin/v1/ontology/candidates", "/admin/v1/ontology/requests/mine"])
def test_page_offset_beyond_bigint_is_422_before_the_db(path):
    """OFFSET 은 PG bigint: 상한까지는 DB 로, 넘으면(상한 + 1 · 10**30) DB 연결 없이 422."""
    ctx = AuthContext(principal_type="user", user_id=UUID(int=1), status="ACTIVE", role="ADMIN", dept_code="FIN",
                      active_pack="it_service", snapshot_at=datetime.now(UTC))
    app = create_app()
    app.state.pool = pool = Pool()
    app.dependency_overrides |= {require_candidate_page: lambda: ctx, require_requester: lambda: ctx}
    ok = request(app, "GET", path, params={"offset": 2**63 - 1})
    assert ok.status_code == 200 and pool.acquired == 1, ok.text
    for offset in (2**63, 10**30):
        res = request(app, "GET", path, params={"offset": offset})
        assert res.status_code == 422 and res.json()["error"]["code"] == "VALIDATION_FAILED", res.text
    assert pool.acquired == 1


def test_every_origin_has_a_source_type():
    assert set(SOURCE_TYPES) == set(CandidatePayload.model_fields["origin"].annotation.__args__)
    assert set(SOURCE_TYPES.values()) == {"llm_approved", "manual"}  # ontology_concept.source_type CHECK
