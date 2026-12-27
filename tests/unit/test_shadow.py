"""그림자: 점수만 남고, A급 · 죽은 채널 · 고장이면 그 칸만 비고 기록은 그대로."""
import dataclasses
import json

import pytest
import test_qa as t
from test_answer_trail import FOUND, VERSIONS
from trial_model import NAMES, FEATURES, model_text, open_slot

from rag_api.knowledge_engine.ranking import Ranker
from rag_api.qa import shadow
from rag_api.qa.evidence import Judged
from rag_api.qa.trail import AnswerTrail, Attempt
from rag_shared import metrics
from rag_shared.models.inline import parse
from rag_shared.models.slots import Features
from rag_shared.policy_settings import DEFAULTS

RANKER = Ranker(4, parse(model_text(weights=[0.0, 0.0, 1.0, 0.0])))  # 키워드 순위가 뒤인 것부터
OPEN = FOUND[1:3]  # B급 · C급


def of_rank(n):
    return dataclasses.replace(OPEN[1], chunk_id=f"IT-C::v1.0::c{n:03}", keyword_rank=n)


def skipped():
    return {s.labels["reason"]: s.value for s in metrics.MODEL_SKIPPED.collect()[0].samples if s.value}


def agreed():
    return {s.labels["agree"]: s.value for s in metrics.MODEL_SHADOW.collect()[0].samples}


def measured(*results):
    trail = AnswerTrail(attempts=[Attempt("question", "hybrid", result, Judged(False, 10)) for result in results], trace_id="qa-" + "0" * 32)
    before = skipped(), agreed()
    shadow.measure(trail, RANKER, DEFAULTS["answer_evidence"])
    grew = lambda now, old: {k: v - old.get(k, 0) for k, v in now.items() if v != old.get(k, 0)}
    run = trail.run(VERSIONS)
    json.dumps(run, allow_nan=False)
    return run, grew(skipped(), before[0]), grew(agreed(), before[1])


def scores(run):
    return [[c.get("shadow_ranking") for c in a["candidates"]] for a in run["attempts"]]


def test_every_search_gets_its_scores(monkeypatch):
    open_slot(monkeypatch)
    run, lost, same = measured(t.result(OPEN), t.result([OPEN[1]]))
    assert scores(run) == [[2.0, 3.0], [3.0]] and not lost and same == {"true": 1}


def test_agreement_is_about_the_chunks_handed_over_not_their_order(monkeypatch):
    open_slot(monkeypatch)
    assert measured(t.result([of_rank(n) for n in range(1, 6)]))[2] == {"true": 1}
    assert measured(t.result([of_rank(n) for n in range(1, 7)]))[2] == {"false": 1}


@pytest.mark.parametrize("reason, results", [
    ("shadow_grade_a", [t.result(OPEN), t.result(FOUND)]), ("shadow_grade_a", [t.result([dataclasses.replace(OPEN[0], doc=dataclasses.replace(OPEN[0].doc, security_level=None))])]),
    ("shadow_channel", [t.result(OPEN, is_fallback=True)])])
def test_grade_a_and_a_dead_channel_leave_the_record_without_scores(monkeypatch, reason, results):
    open_slot(monkeypatch)
    run, lost, same = measured(*results)
    assert {s for row in scores(run) for s in row} == {None} and lost == {reason: 1} and not same


@pytest.mark.parametrize("reason, measure", [("shadow_error", lambda found: 1 / 0), ("shadow_not_finite", lambda found: [[float("inf")] * 4] * len(found)), ("shadow_error", lambda found: FEATURES.measure(found)[:-1])])
def test_a_broken_shadow_does_not_lose_the_record(monkeypatch, reason, measure):
    open_slot(monkeypatch, Features(NAMES, measure))
    run, lost, same = measured(t.result(OPEN))
    assert scores(run) == [[None, None]] and lost == {reason: 1} and not same


def test_an_answer_that_never_searched_has_nothing_to_score():
    assert measured()[1:] == ({}, {})
