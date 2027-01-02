"""관문의 판정: 점수 하나라도 나빠지거나 빠지면 막음."""
import json

import pytest
from trial_lab import RETRIEVAL, USED, changed, side

import model_gate as cmd
from rag_shared.models.slots import SLOTS, Gate, Slot
from rag_shared.policy_settings import DEFAULTS, parse_setting

def failed(tmp_path, policy=DEFAULTS["model_gate"], **changes):
    checks = cmd.judge("ranking", side(tmp_path, "now"), side(tmp_path, "candidate", **changes), policy)
    return [c.name for c in checks if not c.ok]


def test_an_equal_model_passes_and_every_score_is_looked_at(tmp_path):
    assert failed(tmp_path) == []
    checks = cmd.judge("ranking", side(tmp_path, "now"), side(tmp_path, "candidate"), DEFAULTS["model_gate"])
    assert [c.name for c in checks] == ["leaks", "law_mixed", "non_current", "model_not_used", "recall", "answer_points", "faithfulness", "not_refused", "compute_ms_p95"]


@pytest.mark.parametrize("name, key, bad", [
    ("leaks", "retrieval__summary.leaks", 1), ("leaks", "qa__summary.must.leaks", 1), ("law_mixed", "retrieval__summary.law_mixed", 1), ("law_mixed", "qa__summary.must.law_mixed", 1),
    ("non_current", "retrieval__summary.non_current_chunks", 1), ("non_current", "qa__questions", [{"id": "Q1", "non_current": ["A::v1::c1"]}]), ("model_not_used", "retrieval__summary.model", {**USED, "not_used": 1}),
    ("recall", "retrieval__summary.served.core.recall5", 0.949), ("answer_points", "ragas__overall.answer_point_coverage", 0.89), ("faithfulness", "ragas__overall.faithfulness", 0.79),
    ("not_refused", "qa__summary.table.insufficient_evidence", {"n": 25, "correct": 22}), ("compute_ms_p95", "retrieval__summary.model", {**USED, "compute_ms_p95": 10.1})])
def test_a_worse_score_stops_it_and_so_does_a_missing_one(tmp_path, name, key, bad):
    assert failed(tmp_path, **{key: bad}) == [name]
    if key == "qa__questions":  # 문항이 없으면 평가 결과가 아님
        with pytest.raises(SystemExit, match="결과가 아닙니다"):
            failed(tmp_path, **{key: ...})
    else:
        assert name in failed(tmp_path, **{key: ...})
    if isinstance(bad, (int, float)):
        assert failed(tmp_path, **{key: None}) == [name]


def test_an_answer_that_could_not_be_judged_makes_the_average_unknown(tmp_path):
    assert failed(tmp_path, ragas__counts={"failed": 1, "evaluated": 1}) == ["answer_points", "faithfulness"]


def test_the_company_decides_how_much_but_never_the_security(tmp_path):
    loose = parse_setting("model_gate", {"not_refused_may_rise": 100, "may_drop": {"recall": 1, "answer_points": 1, "faithfulness": 1}, "compute_ms_p95": 50})
    worse = {"retrieval__summary.served.core.recall5": 0.1, "ragas__overall": {"answer_point_coverage": 0.1, "faithfulness": 0.1}, "qa__summary.table.insufficient_evidence": {"n": 25, "correct": 0}}
    assert failed(tmp_path, loose, **worse) == []
    assert failed(tmp_path, loose, retrieval__summary=changed(RETRIEVAL["summary"], "leaks", 1)) == ["leaks", "model_not_used", "compute_ms_p95"]


@pytest.mark.parametrize("key, value", [("retrieval__config.code_sha", "other"), ("retrieval__questions", [{"id": "Q2"}]), ("ragas__meta.judge_model", "k"), ("qa__questions", [])])
def test_the_two_evaluations_must_be_alike(tmp_path, key, value):
    assert cmd.same_conditions(side(tmp_path, "now"), side(tmp_path, "candidate"))
    assert not cmd.same_conditions(side(tmp_path, "now"), side(tmp_path, "candidate", **{key: value}))


def test_the_judging_must_be_of_these_answers(tmp_path):
    assert side(tmp_path, "candidate").judged() and not side(tmp_path, "candidate", ragas__meta={"answers_sha": "other"}).judged()
    assert not side(tmp_path, "candidate", qa__config={"answers_sha": None}, ragas__meta={"answers_sha": None}).judged()
    assert side(tmp_path, "candidate", ragas__meta={"answers_sha": "a1"}).models() == {"sha", None}  # 규칙의 답을 채점한 것
    assert side(tmp_path, "candidate").models() == {"sha"} and side(tmp_path, "candidate", qa__config={}).models() == {"sha", None}


def test_another_slot_brings_its_own_scores(tmp_path, monkeypatch):
    monkeypatch.setitem(SLOTS, "secret_test", Slot("pipeline", "stop", "served", None, Gate(zero=("left_amounts",), not_higher=("wrongly_hidden",))))

    def scored(**scores):
        path = tmp_path / "s.json"
        path.write_text(json.dumps({"model_sha256": "sha", "scores": scores}))
        return cmd.read_side([path])
    judge = lambda **scores: [c.name for c in cmd.judge("secret_test", scored(left_amounts=3, wrongly_hidden=5), scored(**scores), DEFAULTS["model_gate"]) if not c.ok]
    assert judge(left_amounts=0, wrongly_hidden=5) == [] and judge(left_amounts=1, wrongly_hidden=5) == ["left_amounts"]
    assert judge(left_amounts=0, wrongly_hidden=6) == ["wrongly_hidden"] and judge() == ["left_amounts", "wrongly_hidden"]


def test_the_result_says_how_much_was_measured(tmp_path):
    assert cmd.measured(side(tmp_path, "now")) == {"retrieval": {"questions": 1, "golden_sha": "g"}, "qa": {"questions": 1, "golden_sha": None}, "ragas": {"questions": 1, "golden_sha": None}}


def test_ranking_requires_all_three_evaluations_and_rejects_scores_summary(tmp_path):
    summary_path = tmp_path / "scores.json"
    summary_path.write_text(json.dumps({"model_sha256": "sha", "scores": {"leaks": 0, "law_mixed": 0, "non_current": 0, "model_not_used": 0,
                                                                          "recall": 1.0, "answer_points": 1.0, "faithfulness": 1.0, "not_refused": 0, "compute_ms_p95": 1.0}}))
    only_scores = cmd.read_side([summary_path])
    assert not cmd.same_conditions(only_scores, only_scores, "ranking")
    assert not only_scores.judged(require_ragas=True)
    assert all(v is None for v in cmd.scores_of(only_scores, "ranking").values())
    full = side(tmp_path, "full")
    assert cmd.same_conditions(full, full, "ranking")
    assert full.judged(require_ragas=True)
    for drop in ("retrieval", "qa", "ragas"):
        partial = cmd.Side({k: v for k, v in full.results.items() if k != drop}, {k: v for k, v in full.files.items() if k != drop})
        assert not cmd.same_conditions(partial, partial, "ranking")
        if drop in ("qa", "ragas"):
            assert not partial.judged(require_ragas=True)
    mixed = cmd.Side(full.results | {"scores": only_scores.results["scores"]}, full.files | only_scores.files)
    assert not cmd.same_conditions(mixed, mixed, "ranking")
