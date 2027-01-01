"""관문에서 등록까지: 실제 `rag_pipeline` 권한으로 표에 넣고, 막힌 것은 MLflow 에도 표에도 없음. MLflow 는 흉내."""
import asyncio
import json

import pytest
import trial_lab
from fake_mlflow import FakeMLflow
from test_api_rate_limits import isolated_db
from trial_model import chosen, open_slot, ref

import model_gate
from rag_shared.models import store
from rag_shared.models.slots import SLOTS, Gate, Slot


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.test")
    open_slot(monkeypatch)
    server = FakeMLflow()
    run_id = trial_lab.train(server, trial_lab.data(tmp_path), tmp_path / "model.json")
    return server, run_id, tmp_path


def written(folder, name, sha, **changes):
    trial_lab.side(folder, name, **changes)
    paths = [folder / f"{name}.{kind}.json" for kind in ("retrieval", "qa", "ragas")]
    for path in paths:
        payload = json.loads(path.read_text())
        payload["meta" if "ragas" in path.name else "config"]["model_sha256"] = sha
        path.write_text(json.dumps(payload))
    return list(map(str, paths))


def with_gate(lab, monkeypatch, scenario):
    server, run_id, folder = lab
    sha = ref((folder / "model.json").read_text()).sha256

    async def run():
        async with isolated_db() as db:
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_pipeline"))

            async def gate(now=None, measured=sha, **changes):
                return await model_gate.main(["--slot", "ranking", "--run", run_id, "--model", str(folder / "model.json"), "--data", str(folder / "manifest.json"),
                                              "--now", *written(folder, "now", now), "--candidate", *written(folder, "candidate", measured, **changes)], transport=server)
            await scenario(db.owner, gate, sha)
    asyncio.run(run())


def test_a_passed_model_is_registered_once_with_everything_needed_to_use_it(lab, monkeypatch):
    server, run_id, folder = lab

    async def scenario(owner, gate, sha):
        assert await gate() == await gate() == 0
        (row,) = await owner.fetch("SELECT *, gate::text AS g, trained_with::text AS t FROM model_artifact")
        assert (row["slot"], row["version"], row["kind"], row["sha256"], row["mlflow_run_id"], row["content"]) == ("ranking", 1, "inline", sha, run_id, (folder / "model.json").read_text())
        assert json.loads(row["g"])["passed"] is True and json.loads(row["g"])["measured"]["candidate"]["retrieval"] == {"questions": 1, "golden_sha": "g"} and json.loads(row["t"])["data_sha256"] == json.loads((folder / "manifest.json").read_text())["sha256"]
        assert server.aliases == {("rag_ranking", "challenger"): 1} and {t["key"] for t in server.models["rag_ranking"][0]["tags"]} >= {"version_code", "version_policy", "model_sha256"}
        assert (await store.load(owner, "ranking", ref(row["content"]))).model
    with_gate(lab, monkeypatch, scenario)


def test_what_did_not_pass_is_nowhere(lab, monkeypatch, capsys):
    server, _, folder = lab

    async def scenario(owner, gate, sha):
        cases = {"measured_this_model": {"measured": "0" * 64}, "compared_with_the_one_in_use": {"now": "1" * 64}, "leaks": {"retrieval__summary.leaks": 1}, "faithfulness": {"ragas__overall.faithfulness": None},
                 "judged_these_answers": {"ragas__meta.answers_sha": "other"}, "same_conditions": {"retrieval__config.golden_sha": "other"}}
        for name, change in cases.items():
            capsys.readouterr()
            assert await gate(**change) == 1
            assert [c["name"] for c in json.loads(capsys.readouterr().out)["checks"] if not c["ok"]] == [name]
        await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('model_ranking', $1::jsonb)", json.dumps(chosen(ref("x", 3))))
        assert await gate() == 1  # 지금 쓰는 모델이 있으면 규칙과 견준 것으로는 안 됨
        assert not server.models and await owner.fetchval("SELECT count(*) FROM model_artifact") == 0
        assert await gate(now=ref("x").sha256) == 0
    with_gate(lab, monkeypatch, scenario)


def test_a_number_that_already_names_another_model_is_not_overwritten(lab, monkeypatch):
    async def scenario(owner, gate, sha):
        from trial_model import register
        server, *_ = lab
        await register(owner, '{"a": 1}', 3)  # MLflow 를 새로 세워 번호가 1부터
        for _ in range(2):
            with pytest.raises(SystemExit, match="판 3"):
                await gate()
        assert not server.models.get("rag_ranking") and not server.aliases  # MLflow 에도 남지 않음
        assert await owner.fetchval("SELECT content FROM model_artifact") == '{"a": 1}'
        # 번호를 DB 까지 올리면 이어짐
        server.models["rag_ranking"] = [{"name": "rag_ranking", "version": str(n), "run_id": "f" * 32, "tags": []} for n in (1, 2, 3)]
        assert await gate() == await gate() == 0 and await owner.fetchval("SELECT max(version) FROM model_artifact") == 4
    with_gate(lab, monkeypatch, scenario)


def test_a_served_model_of_a_slot_that_must_stop_goes_the_same_way(tmp_path, monkeypatch):
    """시험용 자리: 등록 → 표 → 이름과 판 읽기. 실제 자리는 그 모델을 붙일 때 엶."""
    from rag_shared.policy_settings import DEFAULTS, KEYS
    monkeypatch.setitem(SLOTS, "secret_test", Slot("pipeline", "stop", "served", None, Gate(zero=("left_amounts",))))
    monkeypatch.setitem(KEYS, "model_secret_test", KEYS["model_ranking"])
    monkeypatch.setitem(DEFAULTS, "model_secret_test", DEFAULTS["model_ranking"])
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.test")
    server = FakeMLflow()
    run_id = trial_lab.train(server, trial_lab.data(tmp_path, slot="secret_test"), tmp_path / "model.json", "trial_trainer:served")
    text = (tmp_path / "model.json").read_text()
    for name, sha in (("now", None), ("candidate", ref(text).sha256)):
        (tmp_path / f"{name}.json").write_text(json.dumps({"model_sha256": sha, "scores": {"left_amounts": 0}}))

    async def run():
        async with isolated_db() as db:
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_pipeline"))
            code = await model_gate.main(["--slot", "secret_test", "--run", run_id, "--model", str(tmp_path / "model.json"), "--data", str(tmp_path / "manifest.json"),
                                          "--now", str(tmp_path / "now.json"), "--candidate", str(tmp_path / "candidate.json")], transport=server)
            held = await store.load(db.owner, "secret_test", ref(text))
            assert code == 0 and store.usable("secret_test", held).name == "pii-reader"
            gone = await store.load(db.owner, "secret_test", ref(text, 2))
            with pytest.raises(store.ModelStopped):
                store.usable("secret_test", gone)
    asyncio.run(run())


def test_ranking_rejects_scores_only_missing_kind_and_mixed_inputs_with_zero_registrations(lab, monkeypatch, capsys):
    server, run_id, folder = lab
    sha = ref((folder / "model.json").read_text()).sha256
    now_paths = written(folder, "now", None)
    cand_paths = written(folder, "candidate", sha)
    perfect = {"leaks": 0, "law_mixed": 0, "non_current": 0, "model_not_used": 0,
               "recall": 1.0, "answer_points": 1.0, "faithfulness": 1.0, "not_refused": 0, "compute_ms_p95": 1.0}
    now_scores = folder / "now.scores.json"
    cand_scores = folder / "candidate.scores.json"
    now_scores.write_text(json.dumps({"model_sha256": None, "scores": perfect}))
    cand_scores.write_text(json.dumps({"model_sha256": sha, "scores": perfect}))

    async def run():
        async with isolated_db() as db:
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_pipeline"))

            async def call(now_files, cand_files):
                capsys.readouterr()
                return await model_gate.main(
                    ["--slot", "ranking", "--run", run_id, "--model", str(folder / "model.json"), "--data", str(folder / "manifest.json"),
                     "--now", *now_files, "--candidate", *cand_files],
                    transport=server,
                )

            # 1. 요약 전용, 2. 세 평가 중 하나 누락(각각), 3. 세 평가 + 요약 혼입: 모두 등록 0건
            bad_cases = [
                ([str(now_scores)], [str(cand_scores)]),
                ([p for p in now_paths if ".retrieval." not in p], [p for p in cand_paths if ".retrieval." not in p]),
                ([p for p in now_paths if ".qa." not in p], [p for p in cand_paths if ".qa." not in p]),
                ([p for p in now_paths if ".ragas." not in p], [p for p in cand_paths if ".ragas." not in p]),
                ([*now_paths, str(now_scores)], [*cand_paths, str(cand_scores)]),
            ]
            for now_files, cand_files in bad_cases:
                assert await call(now_files, cand_files) == 1
                failed = {c["name"] for c in json.loads(capsys.readouterr().out)["checks"] if not c["ok"]}
                assert "required_evaluations" in failed
                assert not server.models and await db.owner.fetchval("SELECT count(*) FROM model_artifact") == 0

            # 4. 정상 세 평가는 그대로 등록됨
            assert await call(now_paths, cand_paths) == 0
            assert len(server.models["rag_ranking"]) == 1
            assert await db.owner.fetchval("SELECT count(*) FROM model_artifact WHERE slot = 'ranking'") == 1
    asyncio.run(run())
