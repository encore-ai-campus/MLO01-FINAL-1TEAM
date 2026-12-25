"""법제처의 답 → 조문 글(rag_pipeline.law.convert). 자료는 실제 답에서 조문 몇 개만 자른 것(tests/fixtures/law)."""
import json
import re
from datetime import date
from pathlib import Path

import pytest

from rag_pipeline.law.convert import LawFormatError, from_law_json, from_rule_xml
from rag_pipeline.law.versions import split_articles

FIXTURES = Path(__file__).parents[1] / "fixtures" / "law"


def _raw(name):
    return (FIXTURES / name).read_bytes()


def _articles(text):
    return dict(split_articles(text.markdown))


def test_law_articles_keep_branch_number_and_chapter():
    law = from_law_json(_raw("law_labor.json"))
    assert (law.number, law.title, law.source_org, law.effective) == ("001872", "근로기준법", "법제처 국가법령정보센터 (고용노동부)", date(2026, 12, 8))
    articles = _articles(law)
    assert list(articles) == ["제1조 (목적)", "제2조 (정의)", "제35조 (삭제)", "제76조의2 (직장 내 괴롭힘의 금지)"]
    assert law.articles == 4 and law.markdown.startswith("# 근로기준법\n\n## 제1장 총칙\n\n### 제1조 (목적)\n제1조(목적) 이 법은")
    assert "## 제6장의2 직장 내 괴롭힘의 금지\n" in law.markdown  # 제목 뒤의 <신설 …> 은 뗌
    assert articles["제35조 (삭제)"].startswith("제35조 삭제 <2019.1.15>\n\n[2019.1.15 법률 제16270호에 의하여 2015.12.23 헌법재판소에서 위헌 결정된")
    assert "부칙" not in law.markdown


def test_law_paragraphs_items_and_subitems():
    law = from_law_json(_raw("law_income.json"))
    text = _articles(law)["제12조 (비과세소득)"]
    assert re.search(r"\n\n  3\. .*\n\n    가\. .*\n\n    머\. .*\n      1\) ", text)  # 호 · 목 · 줄로 나뉜 목
    assert "제1조의2 (정의)" in _articles(law)
    assert "## 제2장 거주자의 종합소득 및 퇴직소득에 대한 납세의무 · 제1절 비과세\n" in law.markdown


def _law_with(**changes):
    law = json.loads(_raw("law_labor.json"))
    node = next(n for n in law["법령"]["조문"]["조문단위"] if n["조문여부"] == "조문")
    node.update(changes)
    return from_law_json(json.dumps(law).encode())


def test_headings_below_a_section_are_kept_in_law_only():
    law = json.loads(_raw("law_labor.json"))
    nodes = law["법령"]["조문"]["조문단위"]
    title = nodes[0]
    law["법령"]["조문"]["조문단위"] = [title | {"조문내용": f"      {text}"} for text in ("제4관 굴착작업", "제1속 굴착면의 기울기 등")] + nodes[1:2] + [
        title | {"조문내용": "제2항 재판상 파양 <개정 2012.2.10>"}] + nodes[2:3]
    markdown = from_law_json(json.dumps(law).encode()).markdown
    assert [line for line in markdown.splitlines() if line.startswith("## ")] == [
        "## 제4관 굴착작업 · 제1속 굴착면의 기울기 등", "## 제4관 굴착작업 · 제1속 굴착면의 기울기 등 · 제2항 재판상 파양"]
    assert "\n## " not in _rule_of("제1조(목적) 가\n제1항 나").markdown


def test_article_that_moved_away_says_so():
    moved = _law_with(조문내용="제336조", 조문번호="336", 조문제목="", 조문참고자료="[종전 제336조는 제333조로 이동 <2023.11.14>]")
    assert split_articles(moved.markdown)[0] == ("제336조 (이동)", "제336조")
    old = _law_with(조문내용="제3조 이 영은 공포한 날부터 시행한다.", 조문번호="3", 조문제목="", 조문참고자료="[제2조에서 이동]")
    assert split_articles(old.markdown)[0][0] == "제3조"  # 제목 없이 내용만 있는 조문


def test_only_notes_about_effect_are_kept():
    unfit = "[전문개정 2010.5.14][헌법불합치, 2021헌마785, 2026.11.26 제17조 제2항은 헌법에 합치되지 아니한다.]"
    for note in (unfit, "[단순위헌, 2014헌바148]", "[본조신설 2023.6.13][부칙 제2조의 규정에 의하여 2027년 12월 31일까지 유효함]"):
        assert split_articles(_law_with(조문참고자료=note).markdown)[0][1].endswith(f"목적으로 한다.\n\n{note}")
    for note in ("[본조신설 2012.2.1]", None):
        assert split_articles(_law_with(조문참고자료=note).markdown)[0][1].endswith("목적으로 한다.")


def test_rule_with_a_cell_per_article():
    rule = from_rule_xml(_raw("rule_cells.xml"))
    assert (rule.number, rule.serial, rule.in_force) == ("21828", 2100000289968, True)
    articles = _articles(rule)
    assert list(articles) == ["제1조 (목적)", "제3조 (전자금융보조업자의 범위)", "제26조 (삭제)", "제27조 (전산원장 통제)"]
    head = rule.markdown[:rule.markdown.index("### 제26조")].rstrip().splitlines()[-1]
    assert head.startswith("## 제3장 전자금융거래의 안전성 확보 및 이용자 보호 · 제7절 업무지속성 부문")


def test_rule_with_every_article_in_one_cell():
    rule = from_rule_xml(_raw("rule_lines.xml"))
    assert list(_articles(rule)) == ["제1-1조 (목적)", "제1-3조 (채권의 회수)", *[h for h in _articles(rule) if h.startswith("제2-")]]
    assert any(h.startswith("제2-1조의2 (") for h in _articles(rule))
    assert "부칙" not in rule.markdown


def test_rule_with_the_same_article_number_twice_is_refused():
    raw = _raw("rule_lines.xml").decode().replace("제1-3조(채권의 회수)", "제1-1조(목적)")
    with pytest.raises(LawFormatError, match="^DUPLICATE_ARTICLE$"):
        from_rule_xml(raw.encode())


def test_rule_without_articles_is_split_by_roman_numerals():
    rule = from_rule_xml(_raw("rule_roman.xml"))
    assert list(_articles(rule)) == ["Ⅰ (목적)", "Ⅱ (정의)", "Ⅵ (유효기간)"]
    assert "<img" not in rule.markdown and "</img" not in rule.markdown
    assert rule.markdown.count("[수식/도표 원문 참조]") == 1


def test_pictures_leave_one_mark_in_their_place():
    text = _rule_of("다음 식에 따른다.\n&lt;img src=\"a\"&gt;&lt;/img&gt;&lt;img src=\"b\"&gt;&lt;/img&gt;\n&lt;IMG id=\"3\"/&gt;\n여기서 가는 &lt;img&gt;&lt;/img&gt; 이다.")
    assert split_articles(text.markdown)[0][1] == "다음 식에 따른다.\n[수식/도표 원문 참조]\n여기서 가는 [수식/도표 원문 참조] 이다."


def test_first_roman_numeral_written_in_latin_letters():
    assert list(_articles(_rule_of("I. 목적\n가\nⅡ. 정  의\n나"))) == ["I (목적)", "Ⅱ (정의)"]


def _rule_of(*cells):
    raw = _raw("rule_roman.xml").decode()
    body = "".join(f"<조문내용>{c}</조문내용>" for c in cells)
    return from_rule_xml(re.sub(r"<조문내용>.*</조문내용>", lambda _: body, raw, flags=re.S).encode())


def test_rule_without_any_heading_is_one_body():
    assert split_articles(_rule_of("이 기준은 이렇다.\n# 제목처럼 보이는 줄").markdown) == [("본문", "이 기준은 이렇다.\n # 제목처럼 보이는 줄")]


def test_quoted_article_line_does_not_start_an_article():
    rule = _rule_of("제1조(목적) 다음과 같다.\n제5조제2항에 따른 것\n제3장에서 정한 것", "제2조(전자(세금)계산서) 둘")
    assert list(_articles(rule)) == ["제1조 (목적)", "제2조 (전자(세금)계산서)"]


def test_unknown_cell_is_refused_instead_of_dropped():
    with pytest.raises(LawFormatError, match="^UNKNOWN_CELL$"):
        _rule_of("제1조(목적) 하나", "제목도 조문도 아닌 글\n둘째 줄")


def test_rule_without_cells_has_no_article():
    assert _rule_of().articles == 0


HTML = b"<!DOCTYPE html PUBLIC '-//W3C//DTD XHTML 1.0'><html><head><meta x='1'></head></html>"


@pytest.mark.parametrize("raw", [HTML, b"", b"{}", b'{"LawSearch": {}}', b'{"\xeb\xb2\x95\xeb\xa0\xb9": []}', b"[" * 200_000])
def test_other_answers_are_not_a_law(raw):
    with pytest.raises(LawFormatError):
        from_law_json(raw)


@pytest.mark.parametrize("raw", [HTML, b"", b"<Law>none</Law>", b"{}"])
def test_other_answers_are_not_a_rule(raw):
    with pytest.raises(LawFormatError):
        from_rule_xml(raw)


@pytest.mark.parametrize("field, value", [("법령ID", "../1"), ("법령ID", ""), ("시행일자", "2026128"), ("시행일자", "20261399"), ("공포일자", None)])
def test_numbers_and_dates_are_digits(field, value):
    law = json.loads(_raw("law_labor.json"))
    law["법령"]["기본정보"][field] = value
    with pytest.raises(LawFormatError, match="^BAD_(NUMBER|DATE)$"):
        from_law_json(json.dumps(law).encode())
