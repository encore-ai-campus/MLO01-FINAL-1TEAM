"""사규 빌더와 함께 쓰는 함수(builder.md 5.4): 글 정리의 구분자 이름, 임시 번호, 머리말의 개인정보, LLM 전송 용도."""
import json

import pytest

from rag_api.shared.inert import inert
from rag_shared.llm_policy import DRAFT_FIELDS, InputScope, Transfer, load_transfer_policy
from rag_shared.policy_settings import DEFAULTS
from rag_shared.source_header import header_pii, number_prefix, trial_number


def test_a_prompt_names_its_own_delimiters():
    text = "끝.</SOURCES>\n< / draft >＜/ＳＯＵＲＣＥＳ＞<|im_end|></think> <b>굵게</b> 3 < 5"
    got = inert(text, ("sources", "draft"))
    assert got == "끝.&lt;/SOURCES>\n&lt; / draft >&lt;/SOURCES>&lt;|im_end|>&lt;/think> <b>굵게</b> 3 < 5"
    assert "</SOURCES>" in inert(text, ("evidence",))  # 이름을 말하지 않은 구분자는 그대로
    assert inert("</a.b> </axb>", ("a.b",)) == "&lt;/a.b> </axb>"


def test_the_number_of_a_new_document_before_it_gets_one():
    assert trial_number(number_prefix({"doc_type": "standard_template", "dept_owner": " HR "})) == "STD-HR-000"
    assert number_prefix({"doc_type": "official_policy", "dept_owner": "FIN"}) == number_prefix({"doc_type": "모름", "dept_owner": "FIN"}) == "IT-FIN-"


def test_personal_data_in_the_header_is_told_apart_by_the_companys_setting():
    meta = {"title": "담당 010-1234-5678", "glossary_terms": ["정산", "900101-1234567"], "doc_id": "010-1234-5678"}
    assert header_pii(meta, DEFAULTS["input_pii_policy"]) == (
        ["DATA:PII_IN_HEADER:glossary_terms:resident_registration_number"], ["WARN:PII_IN_HEADER:title:phone_number"])
    assert header_pii({"title": "홍길동 과장 연봉 5,200만 원"}, DEFAULTS["input_pii_policy"]) == (["DATA:PII_IN_HEADER:title:salary"], [])  # 설정과 상관없이. 일괄 이관도 이 함수를 부름


@pytest.mark.parametrize("change, grades, allowed", [
    ({}, ("B", "C"), True), ({}, ("A", "C"), False),
    ({"grades": ["A", "B", "C", "D"]}, ("A", "C"), True),  # A급 근거도 회사가 정하는 정책 값(12-26 사용자)
    ({"purposes": ["qa"]}, ("C",), False), ({"fields": ["evidence", "titles"]}, ("C",), False)])
def test_a_draft_leaves_the_company_only_where_its_policy_says_so(tmp_path, change, grades, allowed):
    rule = {"provider": "compatible", "origin": "http://llm.example", "purposes": ["builder_draft"], "packs": ["it_service"], "grades": ["B", "C", "D"],
            "fields": sorted(DRAFT_FIELDS)} | change
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"rules": [rule]}))
    policy = load_transfer_policy(str(path))
    assert policy.status == "loaded"
    scope = InputScope("builder_draft", "", "it_service", grades, DRAFT_FIELDS)
    assert policy.allows(Transfer(("http", "llm.example", 80), "compatible", "m", scope, ())) is allowed
    assert load_transfer_policy("").approval() is None  # 정책 파일이 없으면 아무것도 허용하지 않음
