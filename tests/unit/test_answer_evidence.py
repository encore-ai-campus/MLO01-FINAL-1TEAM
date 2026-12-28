"""회사가 정하는 근거 판정(`answer_evidence`): 더한 조건을 넘기기 전과 싣기 전에 한 번씩 세는지, 기준값만 바꿔 답이 바뀌는지, 못 보는 문서가 드러나지 않는지."""
import asyncio
import dataclasses
import json
import random
from typing import Literal

import pytest
import test_qa as t
from fakes import SENT_CHUNK, FakeLLM
from test_qa import dictionary, stats  # noqa: F401  (autouse 고정물)

from readers import default_reader
from rag_api.audit.later import drain
from rag_api.contracts.qa import QARequest
from rag_api.knowledge_engine import term_stats
from rag_api.qa import evidence, service
from rag_api.qa.trail import AnswerTrail
from rag_shared.llm import LLMFailed
from rag_shared.policy.who import PolicyModel
from rag_shared.policy_settings import DEFAULTS, parse_setting

RAW = DEFAULTS["answer_evidence"].model_dump(mode="json")
P1, P2, S1, S2 = t.chunk("P1"), t.chunk("P2"), t.chunk("S1", tier=2), t.chunk("S2", tier=2)
OFFICIAL, DISTINCT = {"piece": "official_documents", "min": 1}, {"piece": "distinct_documents", "min": 2}


def rule(*checks, **changes):
    return parse_setting("answer_evidence", RAW | {"checks": list(checks)} | changes)


def cites(*which):
    """넘긴 근거의 몇 번째를 인용할지 정한 LLM."""
    return FakeLLM(lambda ids: {"status": "answered", "answer": [{"text": "답.", "citations": [ids[i]]} for i in which]})


def ask(company, engine, llm=None, **req):
    """(응답, 감사 `qa_answer`, 계산 기록, 거부 감사). 물음은 `정산`."""
    trail, pool = AnswerTrail(), t.AuditPool()

    async def go():
        r = await service.answer(engine, llm, t.RULES, dataclasses.replace(t.SETTINGS, evidence=company), QARequest(**{"question": "정산"} | req),
                                 default_reader(t.FIN), "qa-test", t.TODAY, pool=pool, ip=None, trail=trail)
        await drain()
        return r
    r = asyncio.run(go())
    trail.finish(r.trace_id, r)
    return r, trail.event(), trail.run({"llm": None}), pool.rows


def counted(run) -> list[tuple]:
    """회사가 더한 조건의 기록: (이름, 센 값, 기준)."""
    return [(p["piece"], p["value"], p["min"]) for p in run["attempts"][-1]["judged"]["pieces"] if p["piece"].endswith("_documents")]


@pytest.mark.parametrize("check, found, value", [(OFFICIAL, [S1, S2], 0), (DISTINCT, [P1, t.chunk("P1", 2)], 1)])
def test_too_few_documents_stop_before_the_llm(check, found, value):
    llm = cites(0)
    r, event, run, _ = ask(rule(check), t.FakeEngine(t.result(found)), llm)
    assert r.result == "insufficient_evidence" and not llm.calls
    assert event["docs"] == [] and run["evidence"] == []  # 넘기지 않은 문서는 감사에 남지 않음
    assert counted(run) == [(check["piece"], value, check["min"])] and run["attempts"][-1]["judged"]["lacking"]
    assert ask(rule(), t.FakeEngine(t.result(found)), cites(0))[0].result == "answered"  # 저장하지 않은 회사


@pytest.mark.parametrize("check, found, one, enough", [(OFFICIAL, [P1, S1], (1,), (0,)), (DISTINCT, [P1, P2], (0,), (0, 1))])
def test_the_answer_must_cite_enough_documents_too(check, found, one, enough):
    """여럿을 넘겨도 인용이 모자라면 근거 부족. 읽힌 문서는 감사에 남음."""
    r, event, run, _ = ask(rule(check), t.FakeEngine(t.result(found)), cites(*one))
    before, after = (value for _, value, _ in counted(run))
    assert r.result == "insufficient_evidence" and before >= check["min"] > after and run["attempts"][-1]["judged"]["lacking"]
    assert {(d["shown"], d["sent"]) for d in event["docs"]} == {(False, True)} and len(event["docs"]) == 2
    r, _, run, _ = ask(rule(check), t.FakeEngine(t.result(found)), cites(*enough))
    assert r.result == "answered" and len(counted(run)) == 2 and not run["attempts"][-1]["judged"]["lacking"]


class LostAnswer(FakeLLM):
    """근거를 보낸 뒤 답을 받지 못함. 그사이 P2 가 닫힘."""
    def __init__(self, engine):
        super().__init__()
        self.engine = engine

    async def parse(self, messages, schema, *, scope=None, **kwargs):
        self.engine.gone = {"P2"}
        raise LLMFailed("LLM_TIMEOUT", "x", sent=True)


@pytest.mark.parametrize("sent", [False, True])
def test_excerpts_left_after_a_document_closed_are_counted_again(sent):
    """남은 발췌가 모자라면 근거 부족. 고른 근거 문서는 읽혔는지와 함께 감사에 남음(audit.md 의 `qa_answer`)."""
    engine = t.FakeEngine(t.result([P1, P2]))
    assert ask(rule(DISTINCT), engine)[0].result == "fallback_excerpts"
    engine.gone = set() if sent else {"P2"}
    r, event, run, _ = ask(rule(DISTINCT), engine, LostAnswer(engine) if sent else None)
    assert r.result == "insufficient_evidence" and [(d["shown"], d["sent"]) for d in event["docs"]] == [(False, sent)] * 2 and counted(run)[-1] == ("distinct_documents", 1, 2)
    assert [e.doc_id for e in ask(rule(), engine)[0].excerpts] == ["P1"]


def test_a_question_about_one_picked_document_needs_only_that_one():
    r, _, run, _ = ask(rule(DISTINCT), t.FakeEngine(t.result([P1])), cites(0), doc_ids=["P1", "P1"])
    assert r.result == "answered" and counted(run) == [("distinct_documents", 1, 1)] * 2


def test_a_picked_document_that_cannot_be_seen_is_counted_and_not_told():
    """고른 둘 가운데 하나를 못 보면 둘을 채우지 못함. 응답은 없는 번호를 고른 때와 글자까지 같고, 감사에는 거부가 남음."""
    def pick(other):
        return ask(rule(DISTINCT), t.FakeEngine(t.result([P1]), visible={"P1"}, hidden={"SECRET": "A"}), cites(0), doc_ids=["P1", other])
    hidden, missing = pick("SECRET"), pick("NOTHING")
    assert hidden[0].result == "insufficient_evidence" and hidden[0].model_dump_json() == missing[0].model_dump_json()
    assert "SECRET" not in hidden[0].model_dump_json() and hidden[1]["docs"] == [] and (len(hidden[3]), len(missing[3])) == (1, 0)


@pytest.mark.parametrize("check, found", [(OFFICIAL, [S1, S2]), (DISTINCT, [P1])])
def test_the_new_conditions_do_not_tell_that_a_hidden_document_exists(check, found):
    """같은 질문이 조건에 걸릴 때, 못 보는 A급이 있든 없든 응답이 글자까지 같음."""
    alone, beside = (ask(rule(check), t.FakeEngine(t.result(found), hidden=hidden), cites(0)) for hidden in ({}, {"SECRET": "A"}))
    assert alone[0].model_dump_json() == beside[0].model_dump_json() and alone[0].message == ask(rule(), t.FakeEngine(t.result([])))[0].message


def test_a_company_changes_only_the_numbers():
    """질문 낱말의 절반을 담은 근거: 기본 0.40 이면 답하고 0.55 면 답하지 않음. 유사도도."""
    half, question = t.chunk("P1", lexemes=("출장비",)), {"question": "출장비 정산"}
    tokens = term_stats.top_coverage(t.result([half]), t.tokenize_ko(question["question"]), term_stats.current(), 10)
    assert 0.4 <= tokens < 0.55
    seen = {least: ask(rule(coverage={"chunks": 10, "min": least}), t.FakeEngine(t.result([half])), cites(0), **question)[0].result for least in (0.40, 0.55)}
    assert seen == {0.40: "answered", 0.55: "insufficient_evidence"}
    assert ask(rule(similarity_min=0.55), t.FakeEngine(t.result([P1], cosine=0.5)), cites(0))[0].result == "insufficient_evidence"


def test_fewer_chunks_are_handed_over():
    llm = cites(0)
    ask(rule(evidence_chunks=2), t.FakeEngine(t.result([P1, P2, S1])), llm)
    assert SENT_CHUNK.findall(llm.calls[0][1]["content"]) == ["E1", "E2"]


def test_the_floor_of_related_laws_is_the_floor_of_the_answer():
    engine = t.FakeEngine(t.result([P1]))
    ask(rule(similarity_min=0.37), engine, cites(0))
    assert engine.queries[0].law_min == 0.37


def random_rule(rng) -> object:
    """저장할 수 있는 아무 값."""
    ratio, chunks = lambda: rng.choice((1.0, 0.001, round(rng.uniform(0.001, 1), 3))), rng.randint(1, 5)
    checks = [c for c in ({"piece": "official_documents", "min": rng.randint(1, chunks)}, {"piece": "distinct_documents", "min": rng.randint(2, max(2, chunks))})
              if c["min"] <= chunks and rng.random() < 0.6]
    rng.shuffle(checks)
    procedure = rng.choice((None, {"one": ratio(), "joined": ratio()}))
    return parse_setting("answer_evidence", {"evidence_chunks": chunks, "similarity_min": ratio(), "followup_min": ratio(), "checks": checks,
                                             "coverage": {"chunks": rng.randint(1, 20), "min": ratio(), "procedure": procedure}})


def test_no_accepted_value_blocks_ample_evidence_and_none_lets_nothing_through():
    """공식 사규 다섯 건이 질문의 낱말을 모두 담고 유사도가 가장 높으면 어떤 설정에서도 답함. 0건이면 어떤 설정에서도 답하지 않음.
    임베딩이 죽어도 낱말은 봄: 하나도 담지 않은 근거로는 답하지 않음."""
    rng, ample = random.Random(4), [t.chunk(f"P{i}", lexemes=("정산", "기한")) for i in range(5)]
    everything = FakeLLM()
    for _ in range(300):
        company, question = random_rule(rng), rng.choice(("정산 기한", "정산 기한 어떤 순서"))
        body = {"question": question} | rng.choice(({}, {"doc_ids": ["P0"]}))
        full = [dataclasses.replace(c, lexemes=t.tokenize_ko(question)) for c in ample][: 1 if "doc_ids" in body else 5]
        assert ask(company, t.FakeEngine(t.result(full, cosine=1.0)), everything, **body)[0].result == "answered", company
        asked = len(everything.calls)
        assert ask(company, t.FakeEngine(t.result([])), everything, **body)[0].result == "insufficient_evidence", company
        assert len(everything.calls) == asked  # LLM 도 부르지 않음
        bare = [t.chunk(f"P{i}", lexemes=()) for i in range(5)]
        assert ask(company, t.FakeEngine(t.result(bare, is_fallback=True)), everything, **body)[0].result == "insufficient_evidence", company


def test_a_new_condition_needs_only_a_model_and_a_function(monkeypatch):
    """시험용 조건 하나를 모델과 함수로만 더함: 흐름 · 기록 코드는 그대로."""
    class FromFinance(PolicyModel):
        piece: Literal["finance_documents"] = "finance_documents"
        min: int

    monkeypatch.setitem(evidence.CHECKS, "finance_documents", lambda docs: sum(d.dept_owner == "FIN" for d in docs))
    company = rule().model_copy(update={"checks": (FromFinance(min=1),)})
    r, _, run, _ = ask(company, t.FakeEngine(t.result([t.chunk("H", dept="HR")])), cites(0))
    assert r.result == "insufficient_evidence" and counted(run) == [("finance_documents", 0, 1)]
    assert ask(company, t.FakeEngine(t.result([P1])), cites(0))[0].result == "answered"


def test_the_record_keeps_its_shape():
    _, _, run, _ = ask(rule(OFFICIAL, DISTINCT), t.FakeEngine(t.result([P1, S1])), cites(0, 1))
    judged = json.loads(json.dumps(run["attempts"][0]["judged"]))
    assert {frozenset(p) for p in judged["pieces"]} == {frozenset(("piece", "value", "min"))} and set(judged) == {"lacking", "chunks", "pieces"}
    assert [p["piece"] for p in judged["pieces"]] == ["coverage", "cosine"] + ["official_documents", "distinct_documents"] * 2
