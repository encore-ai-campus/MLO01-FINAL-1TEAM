"""등록 전의 모델을 켠 평가: 결과가 어느 파일로 잰 것인지 말하고, 1단계와 2단계가 같은 모델이어야 하고, 섞인 법령을 셈."""
import asyncio
import dataclasses
import hashlib
import json

import pytest
import test_eval_compare as base
from test_eval_compare import folder  # noqa: F401  (고정물)
from trial_model import model_text, open_slot

import eval_compare
import eval_model
import eval_qa
import eval_retrieval
from rag_api.knowledge_engine import ranking
from rag_api.shared.config import Config
from rag_shared.policy_settings import DEFAULTS


@pytest.fixture
def model(tmp_path, monkeypatch):
    """가짜 엔진이 진짜처럼 모델에게 차례를 물음."""
    open_slot(monkeypatch)
    by_rule = base.Engine.retrieve

    async def retrieve(self, q, who, *, today):
        found = await by_rule(self, q, who, today=today)
        ordered = ranking.reorder(q.ranker, found.chunks, degraded=False)
        return dataclasses.replace(found, chunks=ordered or found.chunks, ranked_by=1 if ordered else None)
    monkeypatch.setattr(base.Engine, "retrieve", retrieve)
    path = tmp_path / "model.json"
    path.write_text(model_text(Config(database_url="x").embed_model))
    return path


def measure(folder, name, **more):  # noqa: F811
    asyncio.run(eval_retrieval.main(folder / f"{name}.retrieval.json", trace=folder / f"{name}.trace.jsonl", today=base.TODAY, **more))
    return json.loads((folder / f"{name}.retrieval.json").read_text())


def answers(folder, name, ref, **more):  # noqa: F811
    code = asyncio.run(eval_qa.main(folder / f"{name}.work.jsonl", folder / f"{name}.qa.json", folder / f"{ref}.retrieval.json", ragas_export=folder / f"{name}.answers.jsonl",
                                    today=base.TODAY, follow_up=False, **more))
    return code, json.loads((folder / f"{name}.qa.json").read_text())


def test_both_evaluations_say_which_file_they_measured(folder, model):  # noqa: F811
    rule, tried = measure(folder, "rule"), measure(folder, "model", model=model)
    sha = hashlib.sha256(model.read_bytes()).hexdigest()
    assert (rule["config"]["model_sha256"], tried["config"]["model_sha256"]) == (None, sha)
    assert "model" not in rule["summary"] and tried["summary"]["model"].items() >= {"not_used": 0, "searches": 6}.items() and tried["summary"]["model"]["compute_ms_p95"] > 0
    assert rule["summary"]["law_mixed"] == tried["summary"]["law_mixed"] == 0
    with pytest.raises(SystemExit, match="모델이 지금과 다르거나"):  # 1단계는 규칙, 2단계는 모델
        answers(folder, "model", "rule", model=model)
    answers(folder, "rule", "rule")
    asked = base.LLM.asked
    _, tried = answers(folder, "model", "model", model=model, base=folder / "rule.answers.jsonl")
    assert tried["config"]["model_sha256"] == sha and tried["summary"]["model"]["not_used"] == 0 and tried["summary"]["must"]["law_mixed"] == 0
    assert base.LLM.asked == asked  # 넘긴 글이 같으면 규칙의 답을 씀
    result = eval_compare.main(folder, ("rule", "model"))
    assert result["recall5"]["against_rule"]["model"]["n"] == 2 and {r["condition"] for r in eval_compare.lines(folder / "joined.jsonl")} == {"rule", "model"}


def test_a_law_among_the_company_results_is_counted_and_fails_the_answers(folder, monkeypatch):  # noqa: F811
    async def laws(self, sql):
        return [{"doc_code": "S"}]
    monkeypatch.setattr(base.Pool, "fetch", laws)
    assert measure(folder, "law")["summary"]["law_mixed"] == 4  # 두 문항 × 두 길
    code, result = answers(folder, "law", "law")
    assert (code, result["summary"]["ok"], result["summary"]["must"]["law_mixed"]) == (1, False, 2)


@pytest.mark.parametrize("change, why", [({"embed_model": "other"}, "embedding"), ({"features": ("a",) * 1, "weights": [1.0]}, "features"), ({"typo": 1}, "모델 파일이 아닙니다")])
def test_a_model_that_would_only_measure_the_rule_is_refused(tmp_path, monkeypatch, change, why):
    open_slot(monkeypatch)
    path = tmp_path / "m.json"
    path.write_text(model_text(**({"embed_model": Config(database_url="x").embed_model} | change)))
    with pytest.raises(SystemExit, match=why):
        eval_model.load(path, Config(database_url="x"), DEFAULTS["search_tuning"])


def test_answers_of_another_run_are_not_taken_for_this_model(folder, model):  # noqa: F811
    """답변 파일의 이름을 다시 쓰면 규칙의 답을 채점하게 됨: 말없이 건너뛰지 않고 멈춤."""
    measure(folder, "rule"), measure(folder, "model", model=model)
    answers(folder, "rule", "rule")
    kept = (folder / "rule.answers.jsonl").read_bytes()
    (folder / "model.answers.jsonl").write_bytes(kept)
    with pytest.raises(SystemExit, match="다른 모델이나 설정"):
        answers(folder, "model", "model", model=model)
    assert (folder / "model.answers.jsonl").read_bytes() == kept
    (folder / "model.answers.jsonl").unlink()
    _, tried = answers(folder, "model", "model", model=model)
    lines = [json.loads(line) for line in (folder / "model.answers.jsonl").read_text().splitlines()]
    assert {line["model_sha256"] for line in lines} == {tried["config"]["model_sha256"]}


def test_a_question_without_the_model_is_counted_after_a_restart(folder, model, monkeypatch):  # noqa: F811
    measure(folder, "model", model=model)
    real = ranking.reorder
    monkeypatch.setattr(ranking, "reorder", lambda *args, **kw: None)  # 처음 돌 때는 모델이 한 번도 못 정함
    _, first = answers(folder, "model", "model", model=model)
    monkeypatch.setattr(ranking, "reorder", real)
    _, again = answers(folder, "model", "model", model=model)
    assert first["summary"]["model"]["not_used"] > 0 and again["summary"]["model"] == first["summary"]["model"]
