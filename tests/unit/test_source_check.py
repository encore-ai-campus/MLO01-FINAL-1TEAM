"""입력 검사(경계 계약 5.4, W1-R4-03A 4.1 오류 코드)."""
from datetime import date, datetime

import pytest

from rag_shared.source_check import (
    DOC_TYPES,
    HEADER_REQUIRED,
    KNOWN_KEYS,
    approval_scope_fits,
    is_nonempty_title,
    is_valid_title,
    security_level,
    validate_header_fields,
    validate_source,
)
from rag_shared.version_header import parse_source, render_header, split_header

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


def test_a_closed_department_is_refused_only_when_it_is_added():
    """끄면 새 배정만 막음(서비스 기획서 v2.0 136줄)."""
    meta = parse_source(SRC)[0] | {"dept_owner": "FIN", "allowed_depts": ["FIN", "OLD"]}
    assert validate_source(meta, departments=DEPTS)[0] == validate_source(meta, departments=DEPTS, had=["FIN"])[0] == ["DATA:UNKNOWN_DEPT"]
    assert validate_source(meta, departments=DEPTS, had=["HR", "OLD"])[0] == []
    assert validate_source(meta | {"dept_owner": "OLD"}, departments=DEPTS, had=["OLD"])[0] == ["DATA:UNKNOWN_DEPT"]
    assert validate_source(meta | {"allowed_depts": ["GONE"]}, departments=DEPTS, had=["GONE"])[0] == ["DATA:UNKNOWN_DEPT"]



def test_valid_source_has_no_errors_or_warnings():
    assert check() == ([], [])


def test_a_department_code_with_an_underscore_fits_every_document_number():
    assert check(doc_id="IT-CS_OPS-001", step_prev=["IT-CS_OPS-002"], step_next=["BM-CS_OPS-0003"], required_form_id="STD-CS_OPS-001") == ([], [])


@pytest.mark.parametrize("key", ["doc_id", "title", "doc_type", "knowledge_pack", "dept_owner", "allowed_depts", "source_tier"])
def test_each_required_key_missing_or_blank(key):
    assert f"DATA:MISSING_FIELD:{key}" in check(**{key: DROP})[0]
    assert f"DATA:MISSING_FIELD:{key}" in check(**{key: ""})[0]


@pytest.mark.parametrize("changes, code", [
    ({"doc_id": "t-fin-001"}, "DATA:INVALID_VALUE:doc_id"),           # 소문자
    ({"doc_id": "T--FIN"}, "DATA:INVALID_VALUE:doc_id"),
    ({"doc_id": "IT-CS OPS-001"}, "DATA:INVALID_VALUE:doc_id"),
    ({"doc_id": "IT-CS_OPS-001\n"}, "DATA:INVALID_VALUE:doc_id"),
    ({"doc_id": "IT-CS_OPS/../X"}, "DATA:INVALID_VALUE:doc_id"),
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


@pytest.mark.parametrize("level, expected", [(None, "A"), ("", "A"), ("B", "B")])
def test_a_version_without_a_level_keeps_the_level_of_the_document(level, expected):
    assert security_level({"allowed_depts": ["FIN"], "security_level": level}, "A") == expected


ALL_KEYS = sorted(KNOWN_KEYS)
# parse_source 가 낼 수 있는 모양(문자열·정수·목록)과 짝이 안 맞는 값
RAW_VALUES = ["x", "7", "[a, b]", "[a]", "[]", "[PUBLIC, HR]", "[1, 2]", "http://[::1", "http://[", "2026-13-45", "٢٠٢٦-١٢-٠١", "A",
              "²", "١", "9" * 10, "123456789"]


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


def test_doc_types_preserves_openapi_enum_order():
    assert DOC_TYPES == ("official_policy", "standard_template", "ojt_guide", "benchmark_reference")


@pytest.mark.parametrize("title, ok", [
    ("시험 규정", True),
    (" 앞뒤 공백 포함 제목 ", True),
    ("가" * 255, True),
    ("가" * 256, True),
    ("", False),
    ("   ", False),
    ("\t\n", False),
    ("\u3000", False),
    (None, False),
    (123, False),
    (["제목"], False),
])
def test_is_nonempty_title_checks_type_and_whitespace_without_length_cap(title, ok):
    assert is_nonempty_title(title) is ok


@pytest.mark.parametrize("title, ok", [
    ("시험 규정", True),
    (" 앞뒤 공백 포함 제목 ", True),
    ("가" * 255, True),
    ("", False),
    ("   ", False),
    ("\t\n", False),
    ("\u3000", False),
    ("가" * 256, False),
    (None, False),
    (123, False),
    (["제목"], False),
])
def test_is_valid_title_checks_type_whitespace_and_length(title, ok):
    assert is_valid_title(title) is ok


@pytest.mark.parametrize("title", ["   ", "\t\n", " \t \n ", "\u3000"])
def test_whitespace_only_title_is_invalid_value_not_missing(title):
    errors, warnings = check(title=title)
    assert errors == ["DATA:INVALID_VALUE:title"] and warnings == []


def test_validate_source_preserves_error_order_across_core_dept_and_optional_checks():
    meta, _ = parse_source(SRC)
    meta["doc_id"] = ""
    meta["title"] = "   "
    meta["dept_owner"] = ""
    meta["allowed_depts"] = ["PUBLIC", "FIN"]
    meta["source_tier"] = ""
    meta["effective_from"] = ""
    meta["step_next"] = "T-FIN-002"
    errors, warnings = validate_source(meta, departments=DEPTS)
    assert warnings == []
    assert errors == [
        "DATA:MISSING_FIELD:doc_id",
        "DATA:MISSING_FIELD:dept_owner",
        "DATA:MISSING_FIELD:source_tier",
        "DATA:INVALID_VALUE:title",
        "DATA:ALLOWED_DEPTS",
        "DATA:MISSING_FIELD:effective_from",
        "DATA:INVALID_VALUE:step_next",
    ]


def test_validate_header_fields_accepts_department_free_and_yaml_loaded_headers():
    base = {
        "doc_id": "IT-FIN-001",
        "title": "지출결의서 기준",
        "doc_type": "official_policy",
        "knowledge_pack": "it_service",
        "source_tier": 1,
        "effective_from": date(2026, 12, 1),
        "effective_to": None,
        "source_org": None,
        "source_url": None,
        "step_prev": None,
        "step_next": ["IT-FIN-002"],
        "required_form_id": None,
        "glossary_terms": None,
        "chapter_id": None,
        "chapter_name": None,
    }
    assert validate_header_fields(base) == []
    # require_effective_from 기본값은 False, True 일 때만 사규·OJT 시행일 누락을 오류로 냄
    without_date = {k: v for k, v in base.items() if k != "effective_from"}
    assert validate_header_fields(without_date) == []
    assert validate_header_fields(without_date, require_effective_from=True) == ["DATA:MISSING_FIELD:effective_from"]


@pytest.mark.parametrize("key", HEADER_REQUIRED)
def test_validate_header_fields_reports_missing_required_keys(key):
    meta = {
        "doc_id": "IT-FIN-001",
        "title": "지출결의서 기준",
        "doc_type": "official_policy",
        "knowledge_pack": "it_service",
        "source_tier": 1,
    }
    del meta[key]
    assert f"DATA:MISSING_FIELD:{key}" in validate_header_fields(meta)


@pytest.mark.parametrize("patch, expected", [
    ({"title": "   "}, "DATA:INVALID_VALUE:title"),
    ({"title": "\t\n"}, "DATA:INVALID_VALUE:title"),
    ({"source_tier": 1.0}, "DATA:INVALID_VALUE:source_tier"),
    ({"source_tier": True}, "DATA:INVALID_VALUE:source_tier"),
    ({"effective_from": datetime(2026, 12, 1, 0, 0)}, "DATA:INVALID_VALUE:effective_from"),
    ({"step_prev": ["bad-id"]}, "DATA:INVALID_VALUE:step_prev"),
    ({"step_next": ["IT-FIN-002", ""]}, "DATA:INVALID_VALUE:step_next"),
    ({"required_form_id": "form 1"}, "DATA:INVALID_VALUE:required_form_id"),
    ({"source_url": "ftp://example.com"}, "DATA:INVALID_VALUE:source_url"),
    ({"glossary_terms": [1]}, "DATA:INVALID_VALUE:glossary_terms"),
    ({"chapter_id": 1}, "DATA:INVALID_VALUE:chapter_id"),
])
def test_validate_header_fields_rejects_invalid_values(patch, expected):
    meta = {
        "doc_id": "IT-FIN-001",
        "title": "지출결의서 기준",
        "doc_type": "official_policy",
        "knowledge_pack": "it_service",
        "source_tier": 1,
        **patch,
    }
    assert expected in validate_header_fields(meta)


def _scope(level, *depts):
    return {"security_level": level, "allowed_depts": list(depts)}


@pytest.mark.parametrize(
    "doc, head, fits",
    [
        (_scope("B", "IT"), _scope("B", "IT"), True),  # 일치
        (_scope("B", "HR", "IT"), _scope("B", "IT", "HR"), True),  # 부서 순서만 다름
        (_scope("B", "IT", "HR"), _scope("B", "IT"), False),  # 문서가 넓음(부서)
        (_scope("B", "HR"), _scope("A", "HR"), False),  # B > A: B 는 모든 ADMIN 이 봄
        (_scope("C", "ALL_EMP"), _scope("B", "HR"), False),  # C > B
        (_scope("D", "PUBLIC"), _scope("C", "ALL_EMP"), False),  # D > C
        (_scope("B", "IT"), _scope("B", "IT", "HR"), True),  # 문서가 좁음(부서)
        (_scope("A", "HR"), _scope("B", "HR"), True),  # 문서가 좁음(등급)
        (_scope("B", "HR"), _scope("C", "ALL_EMP"), True),
        (_scope("D", "PUBLIC"), _scope("D", "PUBLIC"), True),
        (_scope("B", "IT"), _scope("B", "IT", "IT"), True),  # 대기 판 부서 중복
        (_scope("B", "IT"), {"allowed_depts": ["IT"]}, False),  # security_level 없음(12-01 전 판)
        (_scope("B", "IT"), split_header(render_header({"doc_id": "X"}))[0], False),  # 값 null
        (_scope("B", "IT"), {}, False),  # 빈 · 읽을 수 없는 머리말
        (_scope("B", "IT"), _scope("C", "IT"), False),  # 등급 · 부서 짝 어김
    ],
)
def test_approval_scope_fits_only_when_document_is_within_pending_scope(doc, head, fits):
    assert approval_scope_fits(doc, head) is fits


@pytest.mark.parametrize("value", ["pdf", "md", "", ["docx"], 1])
def test_the_format_written_by_the_server_is_refused_in_an_uploaded_header(value):
    """원본의 형식 칸은 서버만 적음(원본 보관의 모양). 올린 파일이 적으면 다른 형식으로 읽힐 수 있어 거부."""
    assert check(source_format=value)[0] == ["DATA:INVALID_VALUE:source_format"]


@pytest.mark.parametrize("key", ["security_level", "effective_from", "effective_to", "source_org", "source_url", "required_form_id", "chapter_id", "chapter_name"])
def test_an_empty_list_is_a_wrong_value_not_a_missing_one(key):
    """`security_level: []` 를 안 적은 것으로 보면 허용 부서로 등급을 짐작하게 됨. 안 적은 것은 없음과 빈 글자뿐."""
    form = {"doc_type": "standard_template", "source_tier": 2}  # 시행일이 필수가 아닌 종류
    assert check(**form, **{key: []}) == ([f"DATA:INVALID_VALUE:{key}"], [])
    assert check(**form, **{key: ""}) == check(**form, **{key: None}) == ([], [])


def test_an_empty_list_where_a_value_is_required_is_one_error():
    assert check(effective_from=[])[0] == ["DATA:MISSING_FIELD:effective_from"] and check(title=[])[0] == ["DATA:MISSING_FIELD:title"]
    assert check(step_prev=[], step_next=[], glossary_terms=[]) == ([], [])  # 목록 칸은 빈 목록이 맞음


@pytest.mark.parametrize("line, errors", [
    ("step_prev: T-FIN-000", []), ("glossary_terms: 적격증빙", []), ("step_prev: null", []),
    ("step_prev: 7", ["DATA:INVALID_VALUE:step_prev"]), ("glossary_terms: 2026", ["DATA:INVALID_VALUE:glossary_terms"]),
    ("step_prev: T-FIN-000, T-FIN-009", ["DATA:INVALID_VALUE:step_prev"]), ("step_prev: 외주 규정", ["DATA:INVALID_VALUE:step_prev"]),
    ("step_prev:\n  - T-FIN-000\n  - T-FIN-009", []), ("step_prev:\n- 외주 규정", ["DATA:INVALID_VALUE:step_prev"]),
    ("step_prev:\n  T-FIN-000", ["DATA:INVALID_VALUE:step_prev"]), ("glossary_terms:\n  적격증빙", ["DATA:INVALID_VALUE:glossary_terms"]),
    ("glossary_terms:\n- 연차: 쉬는 날", ["DATA:INVALID_VALUE:glossary_terms"]),
])
def test_a_list_key_written_without_brackets_is_read_or_reported(line, errors):
    """읽지 못한 값을 말없이 비우지 않음."""
    meta, _ = parse_source(SRC.replace("step_next:", f"{line}\nstep_next:"))
    assert validate_source(meta, departments=DEPTS)[0] == errors
