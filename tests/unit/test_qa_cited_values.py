"""Fixture-only regressions for the optional local answer check."""
from dataclasses import replace

import pytest

from rag_api.qa.cited_values import ground
from rag_api.shared.config import Config
from test_qa import FakeEngine, FakeLLM, ask, chunk, dictionary, enough, pair_engine, result, sentences, stats
from test_qa_multiturn import _ask, _turn


QUESTION = "가을 연수 참가비는 얼마인가요?"
BODY = "가을 연수 참가비는 12,500원이다."
RAW = "참가비는 15만원입니다."
MISSING = "참가비 기준은 연수 규정을 확인하세요."
LOCAL = Config(database_url="x", llm_provider="compatible", llm_base_url="http://localhost:8000/v1", llm_model="local")


def sample(text=BODY, tier=1):
    return replace(chunk("P", tier=tier), content=text)


@pytest.mark.parametrize(("source", "answer"), [
    ("**10**일", "10일"), ("오전 11:00", "11:00"), ("100,000원", "10만 원"),
    ("18:00", "오후 6시"), ("18:00", "18시"), ("09:30", "9시 30분"),
    ("2027-02-28", "2027년 2월 28일"), ("３일", "3일"), ("9만 5천원", "95,000원"),
    ("오전 12시", "00:00"), ("오후 12시", "12:00"), ("1.5만 원", "15,000원"),
])
def test_equivalent_notation(source, answer):
    for a, b in [(source, answer), (answer, source)]:
        kept = [(b, [0])]
        assert ground(QUESTION, kept, [sample(a)], conflicts=False) == kept


@pytest.mark.parametrize(("source", "answer"), [
    ("9만 5천원", "3만 5천원"), ("오전 9시", "오후 9시"), ("18:05", "18시"),
    ("7영업일", "7일"), ("2주", "14일"), ("1시간", "60분"), ("18시", "18시와 19시"),
    ("2027-02-28", "2027년 2월 27일"), ("1만원", "1만원 또는 2만원"),
])
def test_distinct_or_partially_supported(source, answer):
    assert not ground(QUESTION, [(answer, [0])], [sample(source)], conflicts=False)


@pytest.mark.parametrize(("question", "body"), [
    (QUESTION, BODY),
    ("도서 대출은 며칠 이내에 반납하나요?", "도서 대출은 9일 이내에 반납한다."),
    ("새봄 강의는 몇 시에 시작하나요?", "새봄 강의는 오전 8시에 시작한다."),
    ("감사 자료 제출 기한은 언제인가요?", "감사 자료 제출 기한은 2027-02-28이다."),
    ("견학 신청은 매월 며칠에 마감하나요?", "견학 신청은 매월 14일에 마감한다."),
    ("퇴근 시각은 몇 시인가요?", "퇴근 시각은 18시이다."),
])
def test_append_complete_clause_without_replacing_model(question, body):
    text = body + " 그러나 신입사원은 해당 없음."
    evidence = [sample(text)]
    assert ground(question, [(body, [0])], evidence, conflicts=False) == [(body, [0])]
    assert ground(question, [(MISSING, [0])], evidence, conflicts=False) == [
        (MISSING, [0]), ("원문 발췌 — " + text, [0])]
    assert not ground(question, [(RAW, [0])], evidence, conflicts=False)


@pytest.mark.parametrize("condition", [
    "신입사원은 무료로 한다.", "계약직은 해당 없음.", "본 조는 정규직에 적용한다.",
    "단 신규 입사자에게 적용하지 아니한다.", "그 밖의 기준은 폐지한다.",
])
def test_exceptions_reach_model_and_survive(enough, monkeypatch, condition):
    monkeypatch.setenv("QA_CITED_VALUES", "1")
    second = replace(sample(condition), chunk_id="other")
    llm = FakeLLM(sentences((BODY, [1]), (condition, [2])), cfg=LOCAL)
    reply = ask(FakeEngine(result([sample(), second])), llm=llm, question=QUESTION)
    assert condition in llm.calls[0][1]["content"]
    assert [s.text for s in reply.answer] == [BODY, condition]
    assert len(reply.evidence) == 2
    both = [(BODY, [0]), (condition, [0])]
    assert ground(QUESTION, both, [sample(BODY + " " + condition)], conflicts=False) == both


@pytest.mark.parametrize(("q", "unrelated"), [
    ("정규직 수습 기간은 몇 개월인가요?", "비정규직 수습 기간은 1개월로 한다."),
    ("법인카드 정산 기한은 언제인가요?", "법인카드 정산 규정은 2024년 1월 1일부터 시행한다."),
    (QUESTION, "겨울 연수 참가비는 20만원이다."),
    (QUESTION, "[가을 연수 참가비는 3만원이다](https://example.invalid)."),
    (QUESTION, "가을 연수 참가비는 " + "4" * 4000 + "원이다."),
    ("가을 연수는 며칠인가요?", "가을 연수는 오전 8시에 시작한다."),
    ("가을 연수는 몇 시에 시작하나요?", "가을 연수는 9시간 후 시작한다."),
    ("가을 연수 기한은 몇 영업일인가요?", "가을 연수 기한은 4일이다."),
    ("가을 연수는 몇 개월인가요?", "가을 연수는 2월에 시작한다."),
])
def test_no_substitution(q, unrelated):
    kept = [(MISSING, [0])]
    assert ground(q, kept, [sample(unrelated)], conflicts=False) == kept


@pytest.mark.parametrize(("question", "answer"), [
    ("시각장애인 직원 지원 제도가 있나요?", "지원은 7일 이내입니다."),
    ("법인카드 한도 상향은 어디에 신청하나요?", "3일 이내에 신청하세요."),
    ("얼마나 주나요?", "3만원"),
])
def test_no_numeric_intent(question, answer):
    assert ground(question, [(answer, [0])], [sample()], conflicts=False) == [(answer, [0])]


@pytest.mark.parametrize(("question", "answer"), [
    ("퇴근 시각은 몇 시인가요?", "「근무」 | 9시~18시"),
    ("병가는 며칠인가요?", "병가는 7일입니다."),
    ("비용이 얼마인가요?", "참가비는 12,500원이고 신규자는 무료입니다."),
])
def test_verbatim(question, answer):
    assert ground(question, [(answer, [0])], [sample(answer)], conflicts=False) == [(answer, [0])]


def test_opt_in_and_citation_boundaries(enough, monkeypatch):
    def run(ref=1, config=LOCAL):
        llm = FakeLLM(sentences((RAW, [ref])), cfg=config)
        return ask(FakeEngine(result([sample()])), llm=llm, question=QUESTION)

    monkeypatch.delenv("QA_CITED_VALUES", raising=False)
    assert run().answer[0].text == RAW
    monkeypatch.setenv("QA_CITED_VALUES", "1")
    assert run(config=None).answer[0].text == RAW
    assert run(2).result != "answered"
    assert run().result != "answered"
    assert not ground(QUESTION, [], [sample()], conflicts=False)
    assert not ground(QUESTION, [(BODY, [1])], [sample(), sample("별도 조항")], conflicts=False)
    assert ground(QUESTION, [("12500원", [0])], [sample()], conflicts=False)
    assert not ground(QUESTION, [("500원", [0])], [sample()], conflicts=False)


def test_conflict_and_secondary_headers(enough, monkeypatch):
    monkeypatch.setenv("QA_CITED_VALUES", "1")
    llm = FakeLLM(sentences(("공통 30일", [1]), ("부서 14일 우선", [2])), cfg=LOCAL)
    reply = ask(pair_engine("C", "S"), llm=llm, question="정산은 며칠 이내인가요?")
    assert len(reply.answer) == 2 and reply.conflict_clauses
    llm = FakeLLM(sentences(("표준 양식 기준은 4일입니다.", [1])), cfg=LOCAL)
    reply = ask(FakeEngine(result([sample(tier=2)])), llm=llm, question="정산은 며칠 이내인가요?")
    assert reply.header and reply.answer[0].text.startswith("표준 양식")
    assert ground(QUESTION, [(RAW, [0, 1])], [sample(), sample()], conflicts=False)


@pytest.mark.parametrize(("question", "duration", "expected"), [
    ("그럼 해외는요?", 99, "insufficient_evidence"),
    ("그럼 해외는 며칠이에요?", 14, "answered"),
])
def test_rewritten_followup(monkeypatch, question, duration, expected):
    monkeypatch.setenv("QA_CITED_VALUES", "1")
    query = "해외 출장 정산은 며칠 이내인가요?"
    llm = FakeLLM(sentences((f"{duration}일 이내입니다.", [1])), cfg=LOCAL,
                  rewrite_reply={"standalone_query": query, "is_followup": True})
    item = replace(sample("해외 출장 정산은 14일 이내이다."), lexemes=["해외", "출장", "정산"])
    reply = _ask(FakeEngine(result([item])), llm=llm, question=question,
                 history=[_turn("user", "국내 출장 정산은 며칠 이내인가요?"), _turn("assistant", "7일 이내입니다.")])
    assert len(llm.rewrite_calls) == 1
    assert reply.result == expected


def test_citations_dropped_metric_ignores_supplemented_excerpt(monkeypatch):
    """`ground()`가 원문 발췌를 1줄 보충해도 `citations_dropped`가 음수나 과소 집계되지 않음."""
    from rag_api.qa import service as qa_service

    monkeypatch.setenv("QA_CITED_VALUES", "1")
    recorded = []
    monkeypatch.setattr(qa_service.metrics, "citations_dropped", lambda n: recorded.append(n))
    item = replace(sample("출장비 정산은 7일 이내에 제출한다."), lexemes=["출장비", "정산"])
    # 1) 탈락 0 + 보충 1 → dropped == 0 (음수 아님)
    llm1 = FakeLLM(sentences(("출장비 정산은 기한 내 제출합니다.", [1])), cfg=LOCAL)
    reply1 = _ask(FakeEngine(result([item])), llm=llm1, question="출장비 정산은 며칠 이내인가요?")
    assert reply1.result == "answered" and len(reply1.answer) == 2
    # 2) 미인용 탈락 1 + 보충 1 → dropped == 1 (보충에 상쇄되어 0이 되지 않음)
    llm2 = FakeLLM(sentences(("출장비 정산은 기한 내 제출합니다.", [1]), ("근거 없는 문장입니다.", [])), cfg=LOCAL)
    reply2 = _ask(FakeEngine(result([item])), llm=llm2, question="출장비 정산은 며칠 이내인가요?")
    assert reply2.result == "answered" and len(reply2.answer) == 2
    assert recorded == [0, 1]
