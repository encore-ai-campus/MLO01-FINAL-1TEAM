"""문서에서 걸린 자리: 제목과 본문의 자리 → `raw_markdown` 의 자리 → 검수 화면의 줄. 번호와 이름은 모두 지어낸 것."""
import typing

import pytest

from rag_api.contracts.documents_admin import PiiKind
from rag_api.documents.admin.findings import AROUND, in_lines
from rag_pipeline.document_pii import DocumentPii, look, look_again
from rag_shared.cleanse import LABELS, Finding, find_pii
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.processing import read_source
from rag_shared.version_header import render_header

POLICY = DEFAULTS["input_pii_policy"]


def places(title, body):
    """(판의 글, 걸린 자리, 화면에 보일 줄)."""
    raw = render_header({"doc_id": "X-1", "title": title, "allowed_depts": ["FIN"]}) + body
    found = look({"title": title}, body, POLICY)
    rows = found.in_raw(raw)
    assert look_again(raw, POLICY) == found and all(0 <= row.start < row.end <= len(raw) for row in rows)
    return raw, [(row.kind, raw[row.start:row.end]) for row in rows], in_lines(raw, rows)


def test_the_kinds_of_the_answer_are_the_kinds_of_the_rules():
    assert set(typing.get_args(PiiKind)) == set(LABELS)


def test_a_clean_document_has_no_place():
    assert places("여비 규정", "숙박비는 1박 100,000원이다.\n") [1:] == ([], []) and not look({"title": "여비 규정"}, "본문", POLICY).needs_review


@pytest.mark.parametrize("title, shown", [("홍길동 연봉 5200만원", "5200만원"), ("홍길동: 연봉 5200만원 # 통지", "5200만원"), ("'홍길동' 연봉 \"5200만원\"", "5200만원")])
def test_an_amount_in_the_title_is_found_in_the_header(title, shown):
    raw, words, [line, *_] = places(title, "본문이다.\n")
    [value] = [row.removeprefix("title: ") for row in raw.split("\n") if row.startswith("title: ")]
    assert words == [("salary", shown)] and (line.line, line.text) == (None, f"title: {value}")


def test_a_title_the_header_writes_in_another_way_is_pointed_at_as_a_whole():
    title = "'홍길동' 연봉: 오천이백"  # 머리말에는 따옴표가 두 개씩
    raw = render_header({"doc_id": "X-1", "title": title, "allowed_depts": ["FIN"]}) + "본문이다.\n"
    [one] = DocumentPii(header=(("title", Finding("salary", 0, len(title), 1.0)),)).in_raw(raw)
    assert raw[one.start:one.end] == "''홍길동'' 연봉: 오천이백"


def test_the_text_values_of_the_header_are_looked_at_like_the_body():
    head = {"doc_id": "010-9999-8888", "title": "담당 900101-1234567 안내", "chapter_name": "성명: 홍길동 연봉: 52,000,000원", "source_org": "재무팀 010-2345-6789", "source_url": "https://a.test/900101-2345678",
            "glossary_terms": ["정산", "4111-1111-1111-1111", "900101", "1234567"], "allowed_depts": ["FIN"]}
    found = look(head, "본문이다.\n", POLICY)
    raw = render_header(head) + "본문이다.\n"
    assert [raw[one.start:one.end] for one in found.in_raw(raw)] == ["900101-1234567", "52,000,000원", "010-2345-6789", "900101-2345678", "[정산, 4111-1111-1111-1111, '900101', '1234567']", "4111-1111-1111-1111"]
    assert found.needs_review and found.warnings == ("WARN:CONVERT_PII_CARD_NUMBER:1", "WARN:CONVERT_PII_PHONE_NUMBER:1", "WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:3", "WARN:SALARY_HIDDEN:1")
    assert look_again(raw, POLICY) == found and not look({"title": "과장급 숙박비", "source_url": "https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=265959&efYd=20250223#0000"}, "본문이다.\n", POLICY).needs_review


def test_a_long_list_of_terms_that_the_version_does_not_keep_has_no_place():
    head = {"doc_id": "X-1", "title": "규정", "glossary_terms": ["010-2345-6789", *(f"용어{n:04}" for n in range(900))]}
    found, raw = look(head, "본문이다.\n", POLICY), render_header(head) + "본문이다.\n"
    assert "010-2345-6789" not in raw and found.needs_review and found.in_raw(raw) == []


def test_the_warnings_tell_the_number_of_places_and_no_value():
    body = "## 제1조\n연락처 010-2345-6789, 010-3456-7890\n홍길동 과장의 연봉은 5,200만 원이다.\n\n## 제2조\n이수민 씨 매월 350만 원, 매월 20만 원\n\n## 제3조\n과장급 연봉은 4,100만 원이다.\n"
    found = look({"title": "규정"}, body, POLICY)
    assert found.warnings == ("WARN:CONVERT_PII_PHONE_NUMBER:2", "WARN:SALARY_HIDDEN:1", "WARN:SALARY_LEFT:3") and len(found.body) == 6


def test_a_number_that_only_has_the_shape_goes_to_a_person():
    """문서는 꼴만 맞아도 검수로, 저절로 가리는 곳은 그대로(점수는 `test_pii_scores.py`)."""
    text = "참고 110-234-567890 과 M12345678\n010-2345-6789\n"
    assert [(one.kind, one.score) for one in look({}, text, POLICY).body] == [("account_number", 0.05), ("passport_number", 0.05), ("phone_number", 0.4)]
    assert [one.kind for one in look({}, text, parse_setting("input_pii_policy", {"document_score": 0.4})).body] == ["phone_number"] == [one.kind for one in find_pii(text, POLICY.hides)]


def test_the_line_is_counted_from_the_body_and_a_long_line_is_cut_around_the_place():
    long = "가" * 5_000 + " 010-2345-6789 " + "나" * 5_000
    _, words, lines = places("규정", f"첫 줄\n둘째 010-3456-7890\n{long}\n010\n4567 8901 끝")
    assert [line.line for line in lines] == [2, 3, 4] and [line.text[line.start:line.end] for line in lines] == [word for _, word in words]
    assert lines[0].text == "둘째 010-3456-7890" and len(lines[1].text) == 2 * AROUND + len("010-2345-6789") and lines[2].text == "010\n4567 8901 끝"


def test_in_raw_deduplicates_same_span_and_kind_keeping_max_score():
    title = "'홍길동' 연봉: 오천이백"
    raw = render_header({"doc_id": "X-1", "title": title, "allowed_depts": ["FIN"]}) + "본문이다.\n"
    dup = DocumentPii(header=(
        ("title", Finding("salary", 0, len(title), 0.6)),
        ("title", Finding("salary", 0, len(title), 0.9)),
    ))
    [one] = dup.in_raw(raw)
    assert one.kind == "salary" and one.score == 0.9


def test_fullwidth_and_zwsp_header_salary_is_normalized_and_detected():
    doc = '---\ndoc_id: X-1\ntitle: "홍길동 연봉 ５,２\u200b００만원"\nsource_url: "https://a.test/path\u200b/１"\n---\n본문이다.\n'
    source = read_source(doc)
    assert source.meta["title"] == "홍길동 연봉 5,200만원"
    assert source.meta["source_url"] == "https://a.test/path/１"
    found_direct = look({"title": "홍길동 연봉 ５,２\u200b００만원"}, "본문이다.\n", POLICY)
    assert any(one.kind == "salary" for _, one in found_direct.header)
