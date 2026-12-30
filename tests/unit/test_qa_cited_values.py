"""Cited extract regressions using synthetic text and a fake local model."""
from dataclasses import replace

import pytest

from rag_api.qa.cited_values import focus, ground
from rag_api.shared.config import Config
from test_qa import FakeEngine, FakeLLM, ask, chunk, dictionary, enough, result, sentences, stats

QUESTION = "가을 연수 참가비는 얼마인가요?"
BODY = "가을 연수 참가비는 12,500원이다."
RAW = "참가비는 15만원입니다."


def sample(text=BODY, tier=1):
    return replace(chunk("P", tier=tier), content=text)


@pytest.mark.parametrize(("question", "body"), [
    (QUESTION, BODY),
    ("도서 대출은 며칠 이내에 반납하나요?", "도서 대출은 9일 이내에 반납한다."),
    ("새봄 강의는 몇 시에 시작하나요?", "새봄 강의는 오전 8시에 시작한다."),
    ("감사 자료 제출 기한은 언제인가요?", "감사 자료 제출 기한은 2027-02-28이다."),
    ("견학 신청은 매월 며칠에 마감하나요?", "견학 신청은 매월 14일에 마감한다."),
])
def test_verbatim_or_marked(question, body):
    evidence = [sample(body + " 다른 문장이다.")]
    assert ground(question, [(body, [0])], evidence, conflicts=False) == [(body, [0])]
    assert ground(question, [(RAW, [0])], evidence, conflicts=False) == [("원문 발췌 — " + body, [0])]


@pytest.mark.parametrize("evidence", [
    [sample("겨울 연수 참가비는 20만원이다.")],
    [sample("가을 연수 참가비는 20일에 낸다.")],
    [sample(BODY + " 다만 신규자는 제외한다.")],
    [sample(BODY + " 가을 연수 참가비는 8만원이다.")],
    [sample("가을 연수 참가비는 미정이다."), sample()],
    [sample(), sample()],
    [sample(tier=2)],
    [sample("[가을 연수 참가비는 3만원이다](https://example.invalid).")],
])
def test_no_ambiguous_or_uncited_value(evidence):
    assert not ground(QUESTION, [(RAW, [0])], evidence, conflicts=False)


def test_conflict_or_missing_citation():
    assert not ground(QUESTION, [(RAW, [0])], [sample()], conflicts=True)
    assert not ground(QUESTION, [], [sample()], conflicts=False)
    assert not ground(QUESTION, [(RAW, [0, 1])], [sample(), sample()], conflicts=False)
    assert not ground("얼마인가요?", [(RAW, [0])], [sample()], conflicts=False)
    assert ground("신청 방법은?", [(RAW, [0])], [sample()], conflicts=False) == [(RAW, [0])]


@pytest.mark.parametrize(("query", "valid", "other_unit"), [
    ("며칠", "3일", "오전 8시"),
    ("몇 시간", "6시간", "6시"),
    ("몇 시에 시작하나요", "오전 9시에 시작", "9시간 후 시작"),
    ("기한은 몇 영업일", "4영업일", "4일"),
    ("몇 개월", "2개월", "2월"),
    ("언제", "오후 6시", "6만원"),
])
def test_requested_unit(query, valid, other_unit):
    def check(value):
        return ground("가을 연수는 " + query + "?", [(RAW, [0])],
                      [sample("가을 연수는 " + value + "로 정한다.")], conflicts=False)

    assert check(valid)
    assert not check(other_unit)


def test_focus_only_before_citation():
    a = sample()
    b = replace(sample("이 규정은 게시일부터 시행한다."), chunk_id="next", section_path="제2조 시행")
    assert focus(QUESTION, [b, a]) == [a]
    assert focus(QUESTION, [a, b]) == [a]
    assert not ground(QUESTION, [(BODY, [1])], [a, b], conflicts=False)
    for other in (chunk("B"), sample(BODY), sample("다만 부칙을 따른다."), sample("참가비는 별도로 정한다."),
                  sample("추가로 10%를 공제한다."), sample("공고일부터 2개월간 시행한다."), sample("내규", tier=2)):
        assert focus(QUESTION, [a, other]) == [a, other]


def test_opt_in_and_citation_boundaries(enough, monkeypatch):
    cfg = Config(database_url="x", llm_provider="compatible", llm_base_url="http://localhost:8000/v1", llm_model="local")

    def run(ref=1, config=cfg):
        llm = FakeLLM(sentences((RAW, [ref])), cfg=config)
        return ask(FakeEngine(result([sample()])), llm=llm, question=QUESTION)

    monkeypatch.delenv("QA_CITED_VALUES", raising=False)
    assert run().answer[0].text == RAW
    monkeypatch.setenv("QA_CITED_VALUES", "1")
    assert run(config=None).answer[0].text == RAW
    assert run(2).result != "answered"
    reply = run()
    assert reply.answer[0].text == "원문 발췌 — " + BODY
    assert reply.answer[0].citations == [reply.evidence[0].chunk_id]
    boilerplate = replace(sample("공고와 함께 시행한다."), chunk_id="next")
    llm = FakeLLM(sentences((RAW, [1])), cfg=cfg)
    reply = ask(FakeEngine(result([boilerplate, sample()])), llm=llm, question=QUESTION)
    assert reply.answer[0].citations == [sample().chunk_id]
    assert "공고와 함께" not in llm.calls[0][1]["content"]
