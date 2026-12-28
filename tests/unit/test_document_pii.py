"""문서에서 걸린 자리: 제목과 본문의 자리 → `raw_markdown` 의 자리 → 검수 화면의 줄. 번호와 이름은 모두 지어낸 것."""
import typing

import pytest

from rag_api.contracts.documents_admin import PiiKind
from rag_api.documents.admin.findings import AROUND, in_lines
from rag_pipeline.document_pii import DocumentPii, look, look_again
from rag_shared.cleanse import LABELS, Finding
from rag_shared.version_header import render_header


def places(title, body, titles=()):
    """(판의 글, 걸린 자리, 화면에 보일 줄)."""
    raw = render_header({"doc_id": "X-1", "title": title, "allowed_depts": ["FIN"]}) + body
    found = look(title, body, titles)
    rows = found.in_raw(raw)
    assert look_again(raw, titles) == found and all(0 <= row.start < row.end <= len(raw) for row in rows)
    return raw, [(row.kind, raw[row.start:row.end]) for row in rows], in_lines(raw, rows)


def test_the_kinds_of_the_answer_are_the_kinds_of_the_rules():
    assert set(typing.get_args(PiiKind)) == set(LABELS)


def test_a_clean_document_has_no_place():
    assert places("여비 규정", "숙박비는 1박 100,000원이다.\n") [1:] == ([], []) and not look("여비 규정", "본문", ()).needs_review


@pytest.mark.parametrize("title, shown", [("홍산 연봉 5200만원", "5200만원"), ("홍산: 연봉 5200만원 # 통지", "5200만원"), ("'홍산' 연봉 \"5200만원\"", "5200만원")])
def test_an_amount_in_the_title_is_found_in_the_header(title, shown):
    raw, words, [line, *_] = places(title, "본문이다.\n")
    [value] = [row.removeprefix("title: ") for row in raw.split("\n") if row.startswith("title: ")]
    assert words == [("salary", shown)] and (line.line, line.text) == (None, f"title: {value}")


def test_a_title_the_header_writes_in_another_way_is_pointed_at_as_a_whole():
    title = "'홍산' 연봉: 오천이백"  # 머리말에는 따옴표가 두 개씩
    raw = render_header({"doc_id": "X-1", "title": title, "allowed_depts": ["FIN"]}) + "본문이다.\n"
    [one] = DocumentPii(title=(Finding("salary", 0, len(title)),)).in_raw(raw)
    assert raw[one.start:one.end] == "'''홍산'' 연봉: 오천이백'"


def test_the_warnings_tell_the_number_of_places_and_no_value():
    body = "## 제1조\n연락처 010-2345-6789, 010-3456-7890\n홍길동 과장의 연봉은 5,200만 원이다.\n\n## 제2조\n과장급 연봉은 4,100만 원이다.\n"
    found = look("규정", body, ())
    assert found.warnings == ("WARN:CONVERT_PII_PHONE_NUMBER:2", "WARN:SALARY_HIDDEN:1", "WARN:SALARY_LEFT:1") and len(found.body) == 4


def test_every_version_told_to_have_pay_has_a_place():
    """금액을 짚지 못한 절은 첫 줄."""
    for body in ("급여\n\n홍산 오천이백\n", "연봉 현황(단위: 백만원)\n\n| 이름 | 금액 |\n| 홍산 | 52 |\n", "월급은 삼백 오십만 원이다.\n"):
        found = look("규정", body, ())
        assert bool(found.warnings) == bool(found.body) == found.needs_review, body


def test_the_line_is_counted_from_the_body_and_a_long_line_is_cut_around_the_place():
    long = "가" * 5_000 + " 010-2345-6789 " + "나" * 5_000
    _, words, lines = places("규정", f"첫 줄\n둘째 010-3456-7890\n{long}\n010\n4567 8901 끝")
    assert [line.line for line in lines] == [2, 3, 4] and [line.text[line.start:line.end] for line in lines] == [word for _, word in words]
    assert lines[0].text == "둘째 010-3456-7890" and len(lines[1].text) == 2 * AROUND + len("010-2345-6789") and lines[2].text == "010\n4567 8901 끝"
