"""용어 사전 관리 입력 정리 · 검사(ontology_concepts.md 3.2 · 3.3, 9경로 계획 C절). DB 가 필요한 판정은 통합 시험."""
import asyncio
import unicodedata
from datetime import UTC, datetime
from uuid import UUID

import pytest
from fakes import settings_snapshot
from feature_rules import feature_rules, without
from pydantic import ValidationError
from asgi_client import request

from rag_api.contracts.ontology import ConceptListResponse, ConceptUpdateRequest
from rag_api.settings import ontology_admin
from rag_api.main import create_app
from rag_shared.auth_context import AuthContext, get_auth_context
from readers import default_reader
from rag_shared.concept_input import ConceptCreateRequest, cleaned
from rag_shared.policy_settings import DEFAULTS
from rag_shared.cleanse import PII_BLOCK
from rag_shared.errors import ApiError
from rag_shared.term_overlap import term_key

LIMITS = DEFAULTS["request_limits"]
ADMIN = AuthContext(principal_type="user", user_id=UUID(int=1), status="ACTIVE", role="ADMIN", dept_code="HR",
                    extra_depts=["FIN"], active_pack="it_service", snapshot_at=datetime.now(UTC))


def field_of(call) -> tuple[int, str | None]:
    with pytest.raises(ApiError) as raised:
        call()
    return raised.value.http_status, raised.value.extra.get("field")


def test_text_is_trimmed_nfc_and_synonyms_deduplicated():
    decomposed = unicodedata.normalize("NFD", "지출결의서")
    out = cleaned({"canonical_term": f"  {decomposed} ", "synonyms": ["지결", " 지결 ", "구품"], "allowed_depts": None}, LIMITS)
    assert out == {"canonical_term": "지출결의서", "synonyms": ["지결", "구품"], "allowed_depts": None}


@pytest.mark.parametrize("fields, field", [
    ({"canonical_term": "   "}, "canonical_term"),
    ({"canonical_term": "가" * 129}, "canonical_term"),
    ({"description": "줄\n바꿈"}, "description"),  # 제어 문자(Cc)
    ({"description": "널\x00"}, "description"),
    ({"canonical_term": "깨진\ud800"}, "canonical_term"),  # 짝 없는 서로게이트(Cs)
    ({"related_doc_ids": ["DOC-1", "\udc00"]}, "related_doc_ids"),
    ({"synonyms": ["정상", "탭\t가운데"]}, "synonyms"),
    ({"synonyms": [f"동의어{i}" for i in range(51)]}, "synonyms"),
    ({"dept_owner": ""}, "dept_owner"),
    ({"related_doc_ids": ["A" * 65]}, "related_doc_ids"),
    ({"concept_id": "con-fin-001"}, "concept_id"),
    ({"concept_id": "-CON"}, "concept_id"),
    ({"concept_id": "C" * 65}, "concept_id"),
])
def test_bad_text_is_422_with_field(fields, field):
    assert field_of(lambda: cleaned(fields, LIMITS)) == (422, field)


def test_concept_id_pattern_accepts_spec_examples():
    assert cleaned({"concept_id": " CON-HR-002B "}, LIMITS) == {"concept_id": "CON-HR-002B"}
    assert cleaned({"concept_id": "9" + "-" * 63}, LIMITS)["concept_id"] == "9" + "-" * 63


def test_term_key_ignores_spaces_and_case():
    assert term_key("지 결") == term_key("지결") and term_key("NDA 양식") == term_key("nda양식")


def test_models_reject_grade_a_unknown_fields_and_null():
    with pytest.raises(ValidationError):
        ConceptCreateRequest(concept_id="X", canonical_term="t", description="d", security_level="A")
    for body in ({"status": "approved"}, {"dept_owner": None}, {"source_doc_id": "D1"}, {"is_active": False}):
        with pytest.raises(ValidationError):
            ConceptUpdateRequest.model_validate(body)
    assert ConceptUpdateRequest.model_validate({"synonyms": []}).model_dump(exclude_unset=True) == {"synonyms": []}
    defaults = ConceptCreateRequest(concept_id="X", canonical_term="t", description="d").model_dump(exclude_none=True)
    assert (defaults["dept_owner"], defaults["security_level"], defaults["term_type"], "allowed_depts" in defaults) == (
        "COMMON", "C", "jargon", False)


@pytest.mark.parametrize("level, depts, sent, expected", [
    ("C", None, set(), ["ALL_EMP"]),
    ("D", None, set(), ["PUBLIC"]),
    ("C", ["HR"], {"security_level"}, ["ALL_EMP"]),  # 등급만 바꾸면 C · D 는 서버가 채움
    ("C", ["ALL_EMP"], {"allowed_depts"}, ["ALL_EMP"]),
    ("B", ["HR", "FIN", "HR"], {"allowed_depts"}, ["HR", "FIN"]),
])
def test_grade_pairs(level, depts, sent, expected):
    assert ontology_admin._acl(level, depts, sent) == expected


@pytest.mark.parametrize("level, depts, sent", [
    ("C", ["HR"], {"allowed_depts"}),
    ("D", ["ALL_EMP"], {"allowed_depts"}),
    ("B", None, set()),
    ("B", ["ALL_EMP"], {"security_level"}),
    ("B", ["HR", "PUBLIC"], {"allowed_depts"}),
])
def test_bad_grade_pairs_are_422_on_allowed_depts(level, depts, sent):
    assert field_of(lambda: ontology_admin._acl(level, depts, sent)) == (422, "allowed_depts")


def test_the_dictionary_asks_only_about_grade_a_outside_the_department():
    sql = ontology_admin.view_sql(default_reader(ADMIN).view.any_dept(), "d")
    assert sql.args == (["HR"],) and "security_level <> 'A'" in sql.text and "NOT" not in sql.text
    # 팩 · 문서 종류로 거르지 않음(다른 팩의 B · C 관련 문서는 보임, 계획 C절 숨김 판정)
    for text in (ontology_admin.ADMIN_CONCEPTS_SQL, ontology_admin.RELATED_DOCS_SQL, sql.text):
        assert "knowledge_pack" not in text.split("FROM ontology_concept")[-1].replace("c.knowledge_pack,", "")
        assert "doc_type" not in text.split("FROM ontology_concept")[-1]


class Conn:
    """`_resolve` 가 보내는 조회 셋(부서 · 볼 수 있는 관련 문서 · 같은 열람 값의 개념)에 고정 답."""

    def __init__(self, visible_docs=(), others=(), depts=("COMMON", "HR", "FIN")):
        self.visible_docs, self.others, self.depts = set(visible_docs), list(others), set(depts)

    async def fetch(self, sql, *args):
        if "FROM ontology_concept c\n" in sql:  # 겹친 용어를 볼 수 있는지
            return self.others
        if "FROM department" in sql:
            return [{"dept_code": d} for d in args[0] if d in self.depts]
        if "FROM document d" in sql:
            return [{"doc_id": d} for d in args[0] if d in self.visible_docs]
        return self.others


CURRENT = {"concept_id": "CON-T-1", "canonical_term": "지출결의서", "synonyms": ["지결"], "description": "d", "term_type": "form",
           "dept_owner": "COMMON", "stored_related_doc_ids": ["A-HIDDEN", "DOC-1"], "related_doc_ids": ["DOC-1"],
           "knowledge_pack": "base", "security_level": "C", "allowed_depts": ["ALL_EMP"]}


def resolve(conn, sent, current=CURRENT):
    return asyncio.run(ontology_admin._resolve(conn, default_reader(ADMIN), current, sent))


def test_hidden_related_ids_are_kept_in_front_and_unseen_ids_are_422():
    conn = Conn(visible_docs={"DOC-2", "DOC-3"})
    assert resolve(conn, {"related_doc_ids": ["DOC-3", "DOC-2"]})["related_doc_ids"] == ["A-HIDDEN", "DOC-3", "DOC-2"]
    assert resolve(conn, {"related_doc_ids": []})["related_doc_ids"] == ["A-HIDDEN"]
    # 못 보는 A급 · 없는 문서는 같은 422
    assert field_of(lambda: resolve(conn, {"related_doc_ids": ["A-HIDDEN"]})) == (422, "related_doc_ids")
    assert field_of(lambda: resolve(conn, {"related_doc_ids": ["NOPE"]})) == (422, "related_doc_ids")
    # 보내지 않으면 저장값 그대로
    assert resolve(conn, {"description": "새 설명"})["related_doc_ids"] == ["A-HIDDEN", "DOC-1"]


def test_synonym_equal_to_canonical_is_dropped_and_departments_must_exist():
    conn = Conn()
    assert resolve(conn, {"canonical_term": "지결"})["synonyms"] == []
    assert resolve(conn, {"synonyms": ["지출결의서", "지출결의"]})["synonyms"] == ["지출결의"]
    assert field_of(lambda: resolve(conn, {"dept_owner": "GHOST"})) == (422, "dept_owner")
    assert field_of(lambda: resolve(conn, {"security_level": "B", "allowed_depts": ["HR", "GHOST"]})) == (422, "allowed_depts")
    assert resolve(conn, {"security_level": "B", "allowed_depts": ["HR"]})["allowed_depts"] == ["HR"]


def test_term_conflict_is_409_with_term_and_other_concept():
    conn = Conn(others=[{"concept_id": "CON-OTHER", "canonical_term": "지출 결의", "synonyms": ["JI-GYEOL"]}])
    with pytest.raises(ApiError) as raised:
        resolve(conn, {"synonyms": ["ji-gyeol"]})
    assert raised.value.http_status == 409
    assert raised.value.extra["detail"] == {"reason": "TERM_CONFLICT", "term": "ji-gyeol", "concept_id": "CON-OTHER"}
    # 표기를 건드리지 않는 수정은 충돌 검사를 하지 않음
    assert resolve(conn, {"description": "설명만"})["synonyms"] == ["지결"]


def test_description_pii_is_400_with_field_or_masked_with_warning():
    assert field_of(lambda: ontology_admin._pii("description", "카드 4111-1111-1111-1111 로 결제", DEFAULTS["input_pii_policy"])) == (400, "description")
    masked, warnings = ontology_admin._pii("reason", "담당 010-1234-5678 확인", DEFAULTS["input_pii_policy"])
    assert "010-1234-5678" not in masked and warnings == ["WARN:PII_IN_REASON"]
    assert ontology_admin._pii("reason", None, DEFAULTS["input_pii_policy"]) == (None, [])
    # 설정이 연락처를 막으면(input_pii_policy.block_types) 사전 설명 · 회수 사유도 400
    assert field_of(lambda: ontology_admin._pii("reason", "담당 010-1234-5678 확인", DEFAULTS["input_pii_policy"].model_copy(update={"block_types": (*PII_BLOCK, "phone_number")}))) == (400, "reason")


@pytest.mark.parametrize("rules, role, status", [
    (None, "ADMIN", 200), (None, "DEPT_MANAGER", 403), (without("edit_dictionary"), "ADMIN", 403), (feature_rules(("EMPLOYEE", "all", ["edit_dictionary"])), "EMPLOYEE", 200),
])
def test_concept_routes_follow_the_setting(rules, role, status):
    """사전 경로 권한은 요청에 고정한 스냅샷의 feature_permissions."""
    app = create_app()
    app.state.pool = None
    if rules is not None:
        app.state.settings_snapshot = settings_snapshot(feature_permissions=rules)

    async def auth():
        return ADMIN.model_copy(update={"role": role})

    app.dependency_overrides[get_auth_context] = auth
    calls = []

    async def list_concepts(*args):
        calls.append(args)
        return ConceptListResponse(concepts=[], trace_id="t")

    ontology_admin_list, ontology_admin.list_concepts = ontology_admin.list_concepts, list_concepts
    try:
        res = request(app, "GET", "/admin/v1/ontology/concepts")
    finally:
        ontology_admin.list_concepts = ontology_admin_list
    assert res.status_code == status, res.text
    assert len(calls) == (status == 200)
    if status == 403:
        assert res.json()["error"]["code"] == "ROLE_REQUIRED"
