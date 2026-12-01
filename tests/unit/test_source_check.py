"""입력 검사(경계 계약 5.4, W1-R4-03A 4.1 오류 코드)."""
import pytest

from rag_api.shared.source_check import KNOWN_KEYS, security_level, validate_source
from rag_api.shared.version_header import parse_source

DEPTS = {"COMMON": True, "HR": True, "FIN": True, "OLD": False}  # OLD: 폐지된 부서
SRC = """---
doc_id: T-FIN-001
title: "시험 규정"
doc_type: official_policy
source_tier: 1
knowledge_pack: it_service
dept_owner: FIN
allowed_depts: ["ALL_EMP"]
effective_from: "2026-12-01"
step_next: [T-FIN-002]
---
# 시험 규정
본문
"""

DROP = object()  # 키를 뺌


def check(**changes):
    meta, _ = parse_source(SRC)
    meta.update(changes)
    for k in [k for k, v in changes.items() if v is DROP]:
        del meta[k]
    return validate_source(meta, departments=DEPTS)



def test_valid_source_has_no_errors_or_warnings():
    assert check() == ([], [])


@pytest.mark.parametrize("key", ["doc_id", "title", "doc_type", "knowledge_pack", "dept_owner", "allowed_depts", "source_tier"])
def test_each_required_key_missing_or_blank(key):
    assert f"DATA:MISSING_FIELD:{key}" in check(**{key: DROP})[0]
    assert f"DATA:MISSING_FIELD:{key}" in check(**{key: ""})[0]


@pytest.mark.parametrize("changes, code", [
    ({"doc_id": "t-fin-001"}, "DATA:INVALID_VALUE:doc_id"),           # 소문자
    ({"doc_id": "T--FIN"}, "DATA:INVALID_VALUE:doc_id"),
    ({"doc_id": "A" * 65}, "DATA:INVALID_VALUE:doc_id"),
    ({"title": "가" * 256}, "DATA:INVALID_VALUE:title"),
    ({"doc_type": "policy"}, "DATA:INVALID_VALUE:doc_type"),
    ({"knowledge_pack": "retail"}, "DATA:INVALID_VALUE:knowledge_pack"),
    ({"source_tier": 3}, "DATA:INVALID_VALUE:source_tier"),
    ({"source_tier": "1"}, "DATA:INVALID_VALUE:source_tier"),          # 따옴표 붙은 숫자는 문자열
    ({"source_tier": True}, "DATA:INVALID_VALUE:source_tier"),
    ({"dept_owner": "XXX"}, "DATA:UNKNOWN_DEPT"),
    ({"dept_owner": "OLD"}, "DATA:UNKNOWN_DEPT"),                      # 폐지 부서는 소관 부서가 될 수 없음
    ({"allowed_depts": ["ALL_EMP", "FIN"]}, "DATA:ALLOWED_DEPTS"),     # PUBLIC·ALL_EMP 는 혼자만
    ({"allowed_depts": ["PUBLIC", "ALL_EMP"]}, "DATA:ALLOWED_DEPTS"),
    ({"allowed_depts": "ALL_EMP"}, "DATA:ALLOWED_DEPTS"),               # 목록이 아님
    ({"allowed_depts": ["FIN", "XXX"]}, "DATA:UNKNOWN_DEPT"),
    ({"security_level": "E"}, "DATA:INVALID_VALUE:security_level"),
    ({"security_level": "D"}, "DATA:INVALID_VALUE:security_level"),     # ALL_EMP 의 짝은 C
    ({"security_level": "B"}, "DATA:INVALID_VALUE:security_level"),
    ({"allowed_depts": ["FIN"], "security_level": "C"}, "DATA:INVALID_VALUE:security_level"),
    ({"allowed_depts": ["PUBLIC"], "security_level": "C"}, "DATA:INVALID_VALUE:security_level"),
    ({"effective_from": ""}, "DATA:MISSING_FIELD:effective_from"),      # 사규 필수
    ({"effective_from": "2026-02-30"}, "DATA:INVALID_VALUE:effective_from"),
    ({"effective_from": "2026/12/01"}, "DATA:INVALID_VALUE:effective_from"),
    ({"effective_to": "내년"}, "DATA:INVALID_VALUE:effective_to"),
    ({"source_url": "www.example.com"}, "DATA:INVALID_VALUE:source_url"),
    ({"source_url": "ftp://example.com/a"}, "DATA:INVALID_VALUE:source_url"),
    ({"step_prev": ["T-FIN-000", "잘못"]}, "DATA:INVALID_VALUE:step_prev"),
    ({"step_next": "T-FIN-002"}, "DATA:INVALID_VALUE:step_next"),
    ({"required_form_id": "form 1"}, "DATA:INVALID_VALUE:required_form_id"),
    ({"glossary_terms": [1]}, "DATA:INVALID_VALUE:glossary_terms"),
])
def test_invalid_values(changes, code):
    assert code in check(**changes)[0]


@pytest.mark.parametrize("changes", [
    {"allowed_depts": ["FIN", "HR"]},
    {"allowed_depts": ["OLD"]},                                         # 허용 부서는 폐지 코드도 부서 코드
    {"allowed_depts": ["PUBLIC"], "security_level": "D"},
    {"allowed_depts": ["FIN"], "security_level": "A"},
    {"allowed_depts": ["FIN"], "security_level": "B"},
    {"doc_type": "standard_template", "source_tier": 2, "effective_from": ""},  # 표준 양식은 시행일 선택
    {"effective_to": "2027-01-01", "source_url": "https://example.com/a?b=1", "required_form_id": "STD-FIN-001"},
])
def test_valid_variants(changes):
    assert check(**changes) == ([], [])


def test_unknown_key_is_a_warning_not_an_error():
    assert check(owner_note="x") == ([], ["WARN:UNKNOWN_KEY:owner_note"])


@pytest.mark.parametrize("depts, level, expected", [
    (["PUBLIC"], None, "D"), (["ALL_EMP"], None, "C"), (["FIN"], None, "B"), (["FIN", "HR"], "", "B"),
    (["FIN"], "A", "A"),  # A 는 명시할 때만
])
def test_security_level_is_given_or_inferred(depts, level, expected):
    assert security_level({"allowed_depts": depts, "security_level": level}) == expected


ALL_KEYS = sorted(KNOWN_KEYS)
# parse_source 가 낼 수 있는 모양(문자열·정수·목록)과 짝이 안 맞는 값
RAW_VALUES = ["x", "7", "[a, b]", "[a]", "[]", "[PUBLIC, HR]", "[1, 2]", "http://[::1", "http://[", "2026-13-45", "٢٠٢٦-١٢-٠١", "A",
              "²", "١", "9" * 5000, "9" * 10, "123456789"]


def raw(key, value):
    return parse_source(f"---\n{key}: {value}\n---\nb")[0][key]


@pytest.mark.parametrize("value", RAW_VALUES)
@pytest.mark.parametrize("key", ALL_KEYS)
def test_any_parsed_value_in_any_key_gives_error_codes_not_an_exception(key, value):
    errors, warnings = check(**{key: raw(key, value)})
    assert all(isinstance(e, str) and e.startswith("DATA:") for e in errors) and all(w.startswith("WARN:") for w in warnings)


@pytest.mark.parametrize("key, value, code", [
    ("doc_type", "[a, b]", "DATA:INVALID_VALUE:doc_type"),
    ("knowledge_pack", "[a, b]", "DATA:INVALID_VALUE:knowledge_pack"),
    ("dept_owner", "[HR, FIN]", "DATA:INVALID_VALUE:dept_owner"),
    ("dept_owner", "7", "DATA:INVALID_VALUE:dept_owner"),
    ("source_url", "http://[::1", "DATA:INVALID_VALUE:source_url"),
    ("source_url", "http://[", "DATA:INVALID_VALUE:source_url"),
])
def test_wrong_shaped_value_gives_the_invalid_value_code(key, value, code):
    assert code in check(**{key: raw(key, value)})[0]


def test_unknown_department_code_still_has_its_own_code():
    assert check(dept_owner="NOPE")[0] == ["DATA:UNKNOWN_DEPT"] and check(dept_owner="OLD")[0] == ["DATA:UNKNOWN_DEPT"]
