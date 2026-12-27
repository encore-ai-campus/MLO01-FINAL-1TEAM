"""넘기지 않은 근거를 인용한 답(QA 기준서 2026-12-01 1.2절 "재생성 또는 …`fallback_excerpts`로 전환"): 한 번 더 부르고, 그래도 틀리면 발췌."""
import asyncio
import dataclasses

import pytest
from fakes import FakeLLM
from test_llm import hang, mock_llm
from test_qa import FakeEngine, ask, chunk, dictionary, result, sentences, stats  # noqa: F401  (autouse 고정물)

from rag_api.qa import generate
from rag_api.qa.prompt import LLMAnswer, cited_positions
from rag_api.shared.llm import LLMFailed
from rag_shared.policy_settings import DEFAULTS

GOOD = sentences(("정산은 30일.", [1]), ("100만 원이 넘으면 본부장 승인.", [2]))
WRONG = sentences(("정산은 30일.", [1]), ("100만 원이 넘으면 본부장 승인.", [9]))
MIXED = sentences(("정산은 30일.", [1]), ("100만 원이 넘으면 본부장 승인.", [2, 9]))
REFUSED = lambda ids: {"status": "insufficient", "answer": []}  # noqa: E731


class Plays(FakeLLM):
    """부를 때마다 다음 답. 숫자는 그만큼 걸린 뒤 다음 것, 예외는 그대로 올림."""
    def __init__(self, *replies):
        super().__init__()
        self.replies = list(replies)

    async def parse(self, messages, schema, *, scope=None, **kwargs):
        reply = self.replies.pop(0)
        if isinstance(reply, float):
            await asyncio.sleep(reply)
            reply = self.replies.pop(0)
        if isinstance(reply, LLMFailed):
            self.calls.append(messages)
            raise reply
        self.reply = reply
        return await super().parse(messages, schema, scope=scope, **kwargs)


def engine(**cfg):
    made = FakeEngine(result([chunk("A"), chunk("B", 2)]))
    made.cfg = dataclasses.replace(made.cfg, **cfg)
    return made


def logged(caplog, event):
    return [r for r in caplog.records if getattr(r, "event", None) == event]


@pytest.mark.parametrize("first", [WRONG, MIXED])
def test_a_wrong_citation_asks_once_more_to_correct_it(caplog, first):
    llm, plain = Plays(first, GOOD), Plays(GOOD)
    ask(engine(), llm=plain)
    r = ask(engine(), llm=llm)
    assert r.result == "answered" and [s.text for s in r.answer] == ["정산은 30일.", "100만 원이 넘으면 본부장 승인."]
    assert plain.calls == [llm.calls[0]] and len(llm.calls) == 2 and llm.scopes[0] == llm.scopes[1]  # 첫 물음은 그대로, 보내는 칸의 이름도 같음
    assert [m["role"] for m in llm.calls[1]] == [m["role"] for m in llm.calls[0]] == ["system", "user"]  # 역할이 번갈아야 하는 모델도 받게
    assert llm.calls[1][0] == llm.calls[0][0] and llm.calls[1][1]["content"] == llm.calls[0][1]["content"] + (
        "\n\n앞의 답이 <EVIDENCE> 에 없는 chunk_id 를 인용했습니다. <EVIDENCE> 에 있는 chunk_id 만 인용해 같은 질문에 다시 답하세요.")
    assert llm.calls[0][1]["content"].endswith("</question>")  # 덧붙인 말은 질문 밖
    assert not [text for text in ("정산은 30일", "본부장 승인", "X9::v1.0") if text in str(llm.calls[1])]  # 앞 답의 글과 틀린 인용은 보내지 않음
    (line,) = logged(caplog, "qa.citation_invalid")
    assert line.trace_id == "qa-test" and line.getMessage() == "넘기지 않은 근거를 인용한 답 문장 2개 가운데 1개"  # 글은 적지 않음


@pytest.mark.parametrize("first", [WRONG, MIXED])
def test_wrong_twice_becomes_excerpts_and_never_a_shorter_answer(caplog, first):
    llm = Plays(first, WRONG)
    r = ask(engine(), llm=llm)
    assert r.result == "fallback_excerpts" and [e.doc_id for e in r.excerpts] == ["A", "B"] and len(llm.calls) == 2
    assert r.status.model_dump() == {"complete": True, "is_fallback": True, "reason_codes": ["LLM_UNAVAILABLE"]}
    assert len(logged(caplog, "qa.citation_invalid")) == 1
    assert [(m.code, m.getMessage()) for m in logged(caplog, "qa.fallback")] == [("LLM_UNAVAILABLE", "LLM 실패 LLM_UNAVAILABLE: citation_invalid")]


def test_a_sentence_without_a_citation_is_only_dropped(caplog):
    llm = Plays(sentences(("정산은 30일.", [1]), ("인용 없음.", [])))
    r = ask(engine(), llm=llm)
    assert [s.text for s in r.answer] == ["정산은 30일."] and len(llm.calls) == 1 and logged(caplog, "qa.citation_invalid") == []


def test_a_refusal_the_second_time_is_insufficient_evidence():
    r = ask(engine(), llm=Plays(WRONG, REFUSED))
    assert r.result == "insufficient_evidence" and r.message == DEFAULTS["answer_texts"].insufficient


@pytest.mark.parametrize("code", ["LLM_TIMEOUT", "LLM_SATURATED", "LLM_UNAVAILABLE"])
def test_a_failed_second_call_keeps_its_own_code(code):
    r = ask(engine(), llm=Plays(WRONG, LLMFailed(code, "x")))
    assert r.result == "fallback_excerpts" and r.status.reason_codes == [code]


def test_no_second_call_when_less_than_five_seconds_are_left():
    llm = Plays(WRONG, GOOD)
    r = ask(engine(llm_timeout_s=4.9), llm=llm)
    assert r.result == "fallback_excerpts" and r.status.reason_codes == ["LLM_UNAVAILABLE"] and len(llm.calls) == 1


def run(llm, limit_s):
    async def go():
        started = asyncio.get_running_loop().time()
        with pytest.raises(LLMFailed) as failed:
            await generate.generate(lambda more="": llm.parse([{"role": "user", "content": f"- chunk_id: E1 | {more}"}] * 2, LLMAnswer),
                                    ["A"], limit_s, "qa-test")
        return failed.value, asyncio.get_running_loop().time() - started
    return asyncio.run(go())


def test_both_calls_together_stay_within_the_limit(monkeypatch):
    monkeypatch.setattr(generate, "RETRY_MIN_S", 0.0)
    failed, took = run(Plays(0.15, WRONG, 60.0, GOOD), 0.3)
    assert (failed.code, failed.sent) == ("LLM_TIMEOUT", True) and 0.25 < took < 0.45  # 둘째는 남은 시간만


def test_evidence_already_sent_stays_sent_when_the_second_call_never_left():
    assert run(Plays(WRONG, LLMFailed("LLM_SATURATED", "x", sent=False)), 20)[0].sent is True


def test_the_time_limit_gives_the_slot_back(monkeypatch):
    """실제 `LLMClient`(HTTP 만 가짜): 남은 시간이 다 되어 멈춘 둘째 호출이 자리를 쥐고 있지 않음."""
    monkeypatch.setattr(generate, "RETRY_MIN_S", 0.0)
    real, _ = mock_llm(monkeypatch, hang, llm_timeout_s=5.0)

    class FirstWrong:
        cfg, calls = real.cfg, 0

        async def parse(self, *args, **kwargs):
            self.calls += 1
            return LLMAnswer(**WRONG(["A"])) if self.calls == 1 else await real.parse([{"role": "user", "content": "q"}], LLMAnswer)
    failed, _ = run(FirstWrong(), 0.1)
    assert failed.code == "LLM_TIMEOUT" and not real._slot.locked()


ONE, TWO = "A::v1.0::c001", "B::v1.0::c002"


@pytest.mark.parametrize("cited, means", [
    (["[E1]"], [ONE]), ([" E1 "], [ONE]), (["[ e2 ]"], [TWO]), (["e1"], [ONE]), (["E1, E2"], [ONE, TWO]), (["[E2],[E1]"], [TWO, ONE]),
    (["[E1, E2]", "E1"], [ONE, TWO]), (["E1,"], [ONE]), ([f"[{ONE}]"], [ONE]), ([ONE.lower(), "E2"], [ONE, TWO])])
def test_a_citation_that_can_be_recognized_is_not_a_wrong_one(caplog, cited, means):
    """QA 기준서 1.2절이 다시 만들라고 한 것은 "존재하지 않거나 비권한 `chunk_id`". 넘긴 근거를 알아볼 수 있게 가리켰으면 맞는 인용."""
    llm = Plays(lambda ids: {"status": "answered", "answer": [{"text": "답.", "citations": cited}]})
    r = ask(engine(), llm=llm)
    assert r.result == "answered" and r.answer[0].citations == means  # 응답에는 늘 원래 chunk_id
    assert len(llm.calls) == 1 and logged(caplog, "qa.citation_invalid") == []


@pytest.mark.parametrize("cited", ["E3", "[E3]", "E1, E3", "E0", "E11", "E 1", "1", "", " ", "[]", ",", "A", "A::v1.0", "A::v2.0::c001", "LAW-API-001",
                                   "C::v1.0::c003"])
def test_a_citation_of_evidence_not_sent_is_still_wrong(cited):
    wrong = lambda ids: {"status": "answered", "answer": [{"text": "답.", "citations": ["E1"]}, {"text": "또.", "citations": [cited]}]}  # noqa: E731
    llm = Plays(wrong, wrong)
    assert ask(engine(), llm=llm).result == "fallback_excerpts" and len(llm.calls) == 2


def test_a_chunk_id_with_a_comma_or_brackets_is_read_as_it_is():
    assert cited_positions(["[예전] 가, 나::v1::c001"], ["[예전] 가, 나::v1::c001"]) == [0]
