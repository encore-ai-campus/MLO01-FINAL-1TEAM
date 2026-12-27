"""회사가 정하는 안내 문구(`answer_texts`): 기본값이 원문과 같은지, 정해진 `{이름}` 만 받는지, 바꾼 문구가 화면의 여섯 자리에 나가는지."""
import dataclasses

import pytest
import test_qa as t
from fakes import FakeLLM
from pydantic import ValidationError
from test_answer_evidence import rule
from test_qa import dictionary, stats  # noqa: F401  (autouse 고정물)

from rag_api.knowledge_engine.types import DiscoverHint
from rag_shared.policy_settings import DEFAULTS, parse_setting

SLOTS = {"insufficient": (), "cooperation_request": ("dept_name", "dept_owner"), "standard_template_header": ("title",), "scheduled_revision": ("effective_from",),
         "conflict_priority": ("title", "dept_name"), "conflict_ask_owner": ("dept_names",), "conflict_each_own": ("title", "dept_name", "other_title", "other_dept_name")}


def test_the_defaults_are_the_agreed_texts():
    """QA 기준서 v2.1 113 · 122 · 44 · 127 · 129줄, 협업안내 v2.4 67 ~ 72줄. 안 적은 칸은 기본값."""
    texts = parse_setting("answer_texts", {})
    assert texts == DEFAULTS["answer_texts"] == parse_setting("answer_texts", {"personal_guides": {}, "legal_disclaimer": {}})
    assert texts.insufficient == "질문하신 내용과 일치하는 사내 규정 근거를 찾지 못했습니다."
    assert texts.cooperation_request.format(dept_name="인사·노무", dept_owner="HR") == (
        "[열람 권한 안내] 요청하신 내용과 관련된 문서는 인사·노무(HR) 소관 내부 한정 문서입니다. 열람이 필요한 경우 "
        "표준 업무협조전(STD-OPS-021)을 통해 인사·노무 부서장에게 열람 협조를 요청해 주세요.")
    assert texts.standard_template_header.format(title="양식") == "현재 본 질문에 직접 해당하는 사내 공식 조항이 없어, 공공 표준 양식([양식])을 기준으로 안내합니다."
    assert texts.scheduled_revision.format(effective_from="2027-01-01") == "[안내] 본 규정은 2027-01-01 시행 예정인 개정판 기준입니다."
    assert texts.legal_disclaimer.text == "※ 본 답변은 사내 규정 원문에 기반한 안내이며 최종 법적·노무적 유권해석은 인사/법무 담당 부서의 확인이 필요합니다."
    assert texts.legal_disclaimer.depts == ("HR", "LGL")
    assert texts.personal_guides.approval == "기안하신 문서의 결재 진행 상태는 사내 그룹웨어 [전자결재] 메뉴에서 확인해 주세요."
    assert list(type(texts.personal_guides).model_fields) == ["approval", "corporate_card", "customer_case", "year_end_tax", "payroll", "attendance", "default"]


@pytest.mark.parametrize("raw", [
    {}, {"insufficient": "근"}, {"insufficient": "가" * 500}, {"cooperation_request": "{dept_name} 에 문의"}, {"cooperation_request": "{dept_owner}·{dept_name}·{dept_name}"},
    {"legal_disclaimer": {"depts": []}}, {"legal_disclaimer": {"depts": ["FIN"]}}, {"personal_guides": {"payroll": "급여 포털"}}, {"insufficient": "<b>글</b>"}])
def test_a_company_may_write_these(raw):
    parse_setting("answer_texts", raw)


@pytest.mark.parametrize("raw", [
    *({key: text} for key in SLOTS for text in ("", " ", " 앞", "뒤 ", "가" * 501, "두\n줄", "탭\t탭", "줄\u2028줄", "줄\x85줄", 1, None, [])),
    *({key: "".join(f"{{{s}}}" for s in slots) + bad} for key, slots in SLOTS.items() for bad in ("{", "}", "{}", "{0}", "{other}", "{{글자}}", "{doc_id}")),
    *({key: f"{{{slots[0]}{more}}}"} for key, slots in SLOTS.items() if slots for more in (":>9999999", "!r", ".x", "[0]", ":{x}", " ")),  # 채우기 문법
    *({key: f"{{{slots[0]}}} {{{slots[0]}:>9}}"} for key, slots in SLOTS.items() if slots),
    {"cooperation_request": "문구만"}, {"cooperation_request": "{dept_owner} 만"}, {"standard_template_header": "제목 없음"}, {"scheduled_revision": "날짜 없음"},
    {"conflict_priority": "{dept_name} 우선"}, {"conflict_ask_owner": "문의"}, {"conflict_each_own": "{title} {dept_name} {other_title}"},
    {"insufficient": "{dept_name}"}, {"standard_template_header": "{{title}}"}, {"standard_template_header": "{{title}title}"},
    {"legal_disclaimer": {"text": "{title}"}}, {"legal_disclaimer": {"depts": ["HR", "HR"]}}, {"legal_disclaimer": {"depts": ["*"]}}, {"legal_disclaimer": {"depts": ["all"]}},
    {"legal_disclaimer": {"depts": ["own_dept"]}}, {"legal_disclaimer": {"depts": [" HR"]}}, {"legal_disclaimer": {"depts": None}}, {"legal_disclaimer": "글"},
    {"personal_guides": {"vacation": "x"}}, {"personal_guides": {"payroll": "{x}"}}, {"personal_guides": None}, {"typo": "x"}])
def test_other_texts_are_refused(raw):
    with pytest.raises(ValidationError):
        parse_setting("answer_texts", raw)


def test_every_place_uses_the_words_of_the_company(monkeypatch):
    company = parse_setting("answer_texts", {
        "insufficient": "근거 없음", "cooperation_request": "{dept_name} 문의({dept_owner})", "standard_template_header": "양식 {title}", "scheduled_revision": "{effective_from} 부터",
        "legal_disclaimer": {"text": "재무 확인", "depts": ["FIN"]}, "personal_guides": {"attendance": "근태 앱", "default": "포털"}})
    monkeypatch.setattr(t, "SETTINGS", dataclasses.replace(t.SETTINGS, texts=company))
    hint = DiscoverHint("HR-1", "인사 제목", "인사", "HR")
    later = t.chunk("S1", tier=2, effective=t.date(2027, 1, 1))
    r = t.ask(t.FakeEngine(t.result([later]), hints=[hint]), llm=FakeLLM())
    assert r.header == "양식 S1 제목" and [n.text for n in r.notices] == ["인사·노무 문의(HR)", "2027-01-01 부터", "재무 확인"]
    assert t.ask(t.FakeEngine(t.result([t.chunk("H1", dept="HR")])), llm=FakeLLM()).notices == []  # 면책은 이제 재무 문서에만
    for question, guide in (("내 연차", "근태 앱"), ("오늘 구내식당 메뉴", "포털")):
        r = t.ask(t.FakeEngine(t.result([])), question=question)
        assert (r.message, [n.text for n in r.notices]) == ("근거 없음", [guide])


def test_a_title_with_braces_is_only_text():
    chunk = t.chunk("S1", tier=2)
    chunk.doc = dataclasses.replace(chunk.doc, title="{title} {0} 서식")
    r = t.ask(t.FakeEngine(t.result([chunk])), llm=FakeLLM())
    assert "([{title} {0} 서식])" in r.header


def test_the_rule_of_evidence_and_the_words_change_together(monkeypatch):
    """회사 다: 서로 다른 문서 두 건과 자기 문구."""
    texts = parse_setting("answer_texts", {"insufficient": "두 문서를 찾지 못함"})
    monkeypatch.setattr(t, "SETTINGS", dataclasses.replace(t.SETTINGS, texts=texts, evidence=rule({"piece": "distinct_documents", "min": 2})))
    assert t.ask(t.FakeEngine(t.result([t.chunk("P1")])), llm=FakeLLM()).message == "두 문서를 찾지 못함"
