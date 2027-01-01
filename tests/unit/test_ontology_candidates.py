"""사전 후보 내용 꼴과 같은 대상 열쇠(정책 설정화 계획 2.1). 경로 · 승인 동작은 통합 시험 test_api_ontology_candidates."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Annotated, Any, Literal
from uuid import UUID

import pytest
from asgi_client import request
from fakes import limited
from pydantic import BaseModel, Field, ValidationError, create_model

from rag_api.contracts.common import cursor_stamp, page_cursor
from rag_api.contracts.feedback_review import review_cursor
from rag_api.main import create_app
from rag_api.ontology_requests import service as requests
from rag_api.ontology_requests.contracts import UpdateChange
from rag_api.ontology_requests.routes import require_requester
from rag_api.settings import ontology_candidates
from rag_api.settings.ontology_candidates import CONCEPT_FIELDS, PAYLOAD_FIELDS, _fields, shown_candidate
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.concept_candidates import CandidatePayload, CandidateScope, CandidateUpdate, SOURCE_TYPES, candidate_key, request_scope
from rag_shared.concept_input import ConceptCreateRequest
from rag_shared.current_version import KST
from rag_shared.errors import ApiError
from rag_shared.policy_settings import DEFAULTS
from rag_shared.term_overlap import term_key

NEW, ON_CONCEPT = "ontology_candidate", "dict_candidate"
SCOPE = {"status": "approved", "security_level": "B", "allowed_depts": ["FIN", "HR"], "source_doc_id": "D-SRC",
         "source_security_level": "B", "source_allowed_depts": ["FIN", "HR"]}  # 요청 때 열람 범위 저장값(부서 정렬)
REVOKE = {"op": "revoke", "origin": "llm", "before": {"status": "approved"}}


def test_update_candidates_are_cleaned_with_the_limits_of_the_request(monkeypatch):
    """승인(후보 → 사전)과 부서의 변경 요청 모두. 한도를 넘으면 사전에 쓰기 전에 422."""
    values = {"canonical_term": "가나다"}
    edit = SimpleNamespace(limits=limited(concept_term_max_chars=2).request_limits, ctx=SimpleNamespace(dept_code="FIN"), pii_policy=DEFAULTS["input_pii_policy"])

    async def own_concept(*_):
        return SCOPE
    monkeypatch.setattr(requests, "_own_concept", own_concept)
    change = UpdateChange(op="update", concept_id="C-1", values=values, reason="고침")
    for call in (ontology_candidates._update(None, edit, {}, SimpleNamespace(values=values)), requests._change(None, edit, change)):
        with pytest.raises(ApiError) as refused:
            asyncio.run(call)
        assert (refused.value.http_status, refused.value.extra["field"]) == (422, "canonical_term")


def test_candidate_key_follows_term_key_with_nfc_and_fits_target_id():
    assert candidate_key("  Ｄｅｖ 결재 ") == candidate_key("ｄｅｖ 결재")
    assert candidate_key("\u1100\u1161") == candidate_key("\uac00")  # NFD 가 = NFC 가
    assert candidate_key("공백 용어") == candidate_key("공백용어") == term_key("공백 용어")  # 표기 충돌 열쇠와 같은 규칙
    # B급이면 부서가 앞에: 부서마다 다른 대상이고, 부서를 붙여 쓴 표기와도 겹치지 않음
    assert len({candidate_key("공백 용어"), candidate_key("공백 용어", "HR"), candidate_key("공백 용어", "FIN"), candidate_key("HR 공백용어")}) == 4
    assert candidate_key("공백 용어", "HR") == "HR 공백용어"
    assert len(candidate_key("가" * 200)) == len(candidate_key("가" * 200, "HR")) == 128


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
    (NEW, {"op": "create", "origin": "llm"}),  # LLM 후보는 새 용어도 그때 열람 범위를 적음
    (NEW, {"op": "create", "origin": "dept_manager", "scope": SCOPE}),  # 사람의 create 는 적어 낸 값이 그때 값
    (ON_CONCEPT, REVOKE),  # update · revoke 는 scope 필수
    (ON_CONCEPT, REVOKE | {"scope": None}),
    (ON_CONCEPT, REVOKE | {"scope": {k: v for k, v in SCOPE.items() if k != "source_doc_id"}}),  # 빠진 항목(null 과 다름)
    (ON_CONCEPT, REVOKE | {"scope": SCOPE | {"extra": "x"}}),
    (ON_CONCEPT, REVOKE | {"scope": SCOPE | {"allowed_depts": "FIN"}}),
    (ON_CONCEPT, REVOKE | {"scope": SCOPE | {"security_level": 2}}),
])
def test_bad_payloads_are_rejected(task_type, payload):
    with pytest.raises(ValidationError):
        CandidatePayload.model_validate(payload, context={"task_type": task_type})


@pytest.mark.parametrize("task_type, payload", [
    (NEW, {"op": "create", "origin": "dept_manager"}),
    (NEW, {"op": "create", "origin": "llm", "scope": SCOPE | {"status": None}}),
    (ON_CONCEPT, REVOKE | {"scope": SCOPE}),
    (ON_CONCEPT, REVOKE | {"scope": SCOPE | {"source_doc_id": None, "source_security_level": None, "source_allowed_depts": None}}),
])
def test_good_payloads_pass(task_type, payload):
    parsed = CandidatePayload.model_validate(payload, context={"task_type": task_type})
    assert parsed.op == payload["op"] and "scope" not in parsed.model_dump()  # 응답 쪽으로 나가지 않음


def test_request_scope_sorts_depts_and_is_the_same_for_submit_and_approval():
    """제출 · 승인이 같은 함수로 개념 행(출처 문서 값 포함)에서 만듦. 부서 순서만 다르면 같고, 하나라도 다르면 다름."""
    row = {"status": "approved", "security_level": "B", "allowed_depts": ["HR", "FIN"], "source_doc_id": "D-SRC",
           "source_security_level": "B", "source_allowed_depts": ["HR", "FIN"], "source_doc_type": "official_policy", "description": "설명"}
    expected = SCOPE | {"source_doc_type": "official_policy"}
    assert request_scope(row).model_dump() == expected
    assert request_scope(row) == CandidateScope.model_validate(expected) == request_scope(row | {"allowed_depts": ["FIN", "HR"]})
    no_source = row | {"source_doc_id": None, "source_security_level": None, "source_allowed_depts": None, "source_doc_type": None}
    assert request_scope(no_source).source_allowed_depts is None
    for name, value in (("status", "revoked"), ("security_level", "C"), ("allowed_depts", ["FIN"]), ("source_doc_id", "D-2"),
                        ("source_security_level", "A"), ("source_allowed_depts", ["FIN", "HR", "SLS"]), ("source_doc_type", "ojt_guide")):
        assert request_scope(row | {name: value}) != request_scope(row), name


@pytest.mark.parametrize("values", [{}, {"related_doc_ids": ["D"]}, {"security_level": "B"}, {"dept_owner": "HR"},
                                    {"knowledge_pack": "base"}, {"description": None}])
def test_update_values_are_terms_synonyms_description_only(values):
    with pytest.raises(ValidationError):
        CandidateUpdate.model_validate(values)


def test_update_values_keep_only_sent_fields():
    assert CandidateUpdate.model_validate({"synonyms": ["새말"]}).model_dump(exclude_unset=True) == {"synonyms": ["새말"]}


class Pool:
    """빈 목록을 돌려주고 연결 수와 넘긴 값을 셈."""

    def __init__(self):
        self.acquired = 0
        self.args = []

    @asynccontextmanager
    async def acquire(self):
        self.acquired += 1
        yield self

    async def fetch(self, *args):
        self.args.append(args)
        return []


CANDIDATES, MINE = "/admin/v1/ontology/candidates", "/admin/v1/ontology/requests/mine"
AT, ID = datetime(2026, 12, 23, 14, 0, 0, 5, tzinfo=KST), UUID(int=7)


def _app():
    ctx = AuthContext(principal_type="user", user_id=UUID(int=1), status="ACTIVE", role="ADMIN", dept_code="FIN",
                      active_pack="it_service", snapshot_at=datetime.now(UTC))
    app = create_app()
    app.state.pool = pool = Pool()
    app.dependency_overrides |= {get_auth_context: lambda: ctx, require_requester: lambda: ctx}
    return app, pool


@pytest.mark.parametrize("path, params, page", [
    (CANDIDATES, {}, "candidates.pending"), (CANDIDATES, {"status": "rejected"}, "candidates.rejected"), (MINE, {}, "mine")])
@pytest.mark.parametrize("at", [AT, datetime(1, 1, 1, 9, tzinfo=KST), datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=KST)])
def test_cursor_of_the_same_list_and_status_reaches_the_db(path, params, page, at):
    """커서 = `<목록 · status>|<한국 시각>|<task_id>`. 그 목록 · status 의 커서는 DB 로(열쇠를 값으로 넘김), 다음 쪽 없으면 null."""
    cursor = page_cursor(page, at, ID)
    assert cursor.startswith(page + "|") and cursor.endswith(f"|{ID}")
    app, pool = _app()
    res = request(app, "GET", path, params=params | {"cursor": cursor})
    assert res.status_code == 200 and pool.acquired == 1 and res.json()["next_cursor"] is None, res.text
    assert at in pool.args[0] and ID in pool.args[0]


def _bad_cursors(page):
    stamp = cursor_stamp(AT)
    return ["", "\x00", "x", f"{page}|{stamp}Z|{ID}", f"{page}|{stamp}+09:00|{ID}", f"{page}|{stamp}|not-a-uuid",
            f"{page}|0001-01-01T00:00:00.000000|{ID}", f"{page}|0001-01-01|{ID}", f"{page}|9999-12-31|{ID}",
            f"{page}|{stamp}|{str(UUID(int=0xABC)).upper()}",f"{page}|{stamp}|{ID}|x", f"{page}|{stamp}\x00|{ID}",
            page_cursor(page, AT, ID).replace(".000005", ""), review_cursor("newest", AT, ID)]


@pytest.mark.parametrize("path, params", [
    (CANDIDATES, {"status": "approved", "cursor": page_cursor("candidates.pending", AT, ID)}),  # 다른 status
    (CANDIDATES, {"cursor": page_cursor("mine", AT, ID)}),  # 다른 목록
    (MINE, {"cursor": page_cursor("candidates.pending", AT, ID)}),
    (CANDIDATES, {"offset": "0"}), (MINE, {"offset": "0"}),  # 쪽 넘김은 cursor 만
    *[(CANDIDATES, {"cursor": c}) for c in _bad_cursors("candidates.pending")],
    *[(MINE, {"cursor": c}) for c in _bad_cursors("mine")],
])
def test_bad_cursors_are_422_before_the_db(path, params):
    app, pool = _app()
    res = request(app, "GET", path, params=params)
    assert res.status_code == 422 and res.json()["error"]["code"] == "VALIDATION_FAILED", res.text
    assert pool.acquired == 0


def test_shown_payload_keeps_defined_fields_in_stored_order_only():
    """응답 내용은 `CandidatePayload` 키 · 개념 필드 중 꼴이 맞는 것만, 저장 순서대로. 관련 문서 ID 는 숨길 것을 뺌."""
    normal = {"op": "update", "origin": "llm", "values": {"synonyms": ["새말"], "description": "새 설명"},
              "before": {"status": "approved", "description": "설명", "related_doc_ids": ["D-1"]},
              "requested_by": None, "source_doc_id": "D-SRC"}
    shown = shown_candidate({"payload": json.loads(json.dumps(normal | {"scope": SCOPE})), "hidden_doc_ids": []})["payload"]
    assert json.dumps(shown) == json.dumps(normal)  # 요청 때 열람 범위(출처 문서 ID 포함)는 내지 않음
    bad = {"related_doc_ids": ["H"], "op": "create", "origin": "llm", "source_doc_id": {"id": "H"},
           "values": {"related_doc_ids": "H", "description": ["H"], "extra": "H", "synonyms": [1], "canonical_term": "용어",
                      "allowed_depts": None},
           "before": [{"related_doc_ids": ["H"]}]}
    assert shown_candidate({"payload": bad, "hidden_doc_ids": ["H"]})["payload"] == {
        "op": "create", "origin": "llm", "values": {"canonical_term": "용어", "allowed_depts": None}}
    kept = shown_candidate({"payload": {"values": {"related_doc_ids": ["H", "D-1"]}}, "hidden_doc_ids": ["H"]})["payload"]
    assert kept == {"values": {"related_doc_ids": ["D-1"]}}
    assert shown_candidate({"payload": ["H"]})["payload"] == {}  # 객체 아닌 내용(DB 제약 전 행)


SAMPLES = {"text": "글", "texts": ["글"], "object": {}, "null": None}
TEXT, TEXTS, OBJECT = {"text", "null"}, {"texts", "null"}, {"object"}


def _accepts(fields: dict) -> dict:
    return {name: {kind for kind, value in SAMPLES.items() if check(value)} for name, check in fields.items()}


def test_field_tables_keep_the_shapes_of_the_current_models():
    assert _accepts(PAYLOAD_FIELDS) == {"op": TEXT, "origin": TEXT, "requested_by": TEXT, "values": OBJECT, "before": OBJECT,
                                        "source_doc_id": TEXT}
    texts = {"synonyms", "related_doc_ids", "allowed_depts"}
    assert _accepts(CONCEPT_FIELDS) == {name: TEXTS if name in texts else TEXT
                                        for name in [*ConceptCreateRequest.model_fields, "status"]}


class _Nested(BaseModel):
    term: str


@pytest.mark.parametrize("annotation", [int, bool, tuple[str, ...], _Nested, list[int], Literal[1, 2], Any])
def test_unknown_field_types_stop_with_the_field_name(annotation):
    """모르는 타입을 글로 보아 정상 값이 응답에서 말없이 빠지지 않게(검토 P3-1). 표는 import 때 만들어져 기동 · 시험 수집이 멈춤."""
    with pytest.raises(TypeError, match="new_field"):
        _fields(create_model("M", new_field=(annotation | None, None)))


def test_object_field_in_concept_table_stops():
    """개념 필드 안의 객체는 숨길 문서 ID 찾기 SQL(한 단계 깊이)을 지나 나가므로 표 단계에서 멈춤."""
    model = create_model("M", __base__=ConceptCreateRequest, meta=(dict[str, Any], {}))
    with pytest.raises(TypeError, match="meta"):
        _fields(model, objects=False)


def test_annotated_text_and_text_list_are_read_through():
    model = create_model("M", a=(Annotated[str, Field(max_length=3)] | None, None),
                         b=(Annotated[list[Annotated[str, Field(min_length=1)]], Field(min_length=1)] | None, None))
    assert _accepts(_fields(model)) == {"a": TEXT, "b": TEXTS}


def test_every_origin_has_a_source_type():
    assert set(SOURCE_TYPES) == set(CandidatePayload.model_fields["origin"].annotation.__args__)
    assert set(SOURCE_TYPES.values()) == {"llm_approved", "manual"}  # ontology_concept.source_type CHECK


def test_shown_hides_reason_and_decision_note_for_unknown_source_type():
    """검토 7 P2: 종류를 모르는 옛 후보에서 before 와 같은 조건으로 reason · decision_note 도 가리고, 전사 관리자는 유지."""
    from view_rules import person
    from rag_shared.policy.document_view import reader
    from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
    from rag_shared.policy_settings.roles import DEFAULT_ROLES

    ojt_only = DocumentViewPermissions.model_validate({"rules": [
        {"who": {"roles": ["ADMIN"]}, "allowed_depts": ["own_dept"], "doc_types": ["ojt_guide"]},
    ], "hide_answers_citing_levels": []})
    hr_ojt = reader(person("ADMIN", "HR"), ojt_only, DEFAULT_ROLES)
    chief = reader(person("COMPANY_ADMIN", "EXEC"), ojt_only, DEFAULT_ROLES)
    task = {
        "status": "rejected", "reason": "사규 옛 사유", "decision_note": "사규 결정 메모",
        "decided_at": "2026-12-31T00:00:00+09:00", "hidden_doc_ids": [],
        "payload": {"op": "update", "origin": "llm", "values": {"description": "새 설명"},
                    "before": {"description": "옛 설명"}, "scope": SCOPE},
    }
    hidden_view = ontology_candidates._shown(dict(task), hr_ojt)
    assert "before" not in hidden_view["payload"]
    assert (hidden_view["reason"], hidden_view["decision_note"]) == (None, None)
    assert (hidden_view["status"], hidden_view["decided_at"]) == ("rejected", "2026-12-31T00:00:00+09:00")
    chief_view = ontology_candidates._shown(dict(task), chief)
    assert chief_view["payload"]["before"] == {"description": "옛 설명"}
    assert (chief_view["reason"], chief_view["decision_note"]) == ("사규 옛 사유", "사규 결정 메모")


def test_same_scope_accepts_legacy_rows_without_source_doc_type_when_rest_matches():
    """검토 7 P2: 종류(source_doc_type)가 없는 옛 행은 나머지 범위가 같으면 일치, 범위가 다르면 불일치, 새 행은 종류도 대조."""
    current = CandidateScope.model_validate(SCOPE | {"source_doc_type": "official_policy"})
    legacy_same = CandidateScope.model_validate(SCOPE)
    legacy_changed = CandidateScope.model_validate(SCOPE | {"source_security_level": "A"})
    new_changed_type = CandidateScope.model_validate(SCOPE | {"source_doc_type": "ojt_guide"})
    assert ontology_candidates._same_scope(current, legacy_same) is True
    assert ontology_candidates._same_scope(current, legacy_changed) is False
    assert ontology_candidates._same_scope(current, new_changed_type) is False
