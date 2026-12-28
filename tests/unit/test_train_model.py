"""학습 명령: 자료를 묶음으로 나누고, 재는 묶음은 한 번만, MLflow 에는 숫자와 해시만. 등록은 끊겨도 한 판."""
import hashlib
import json

import httpx
import pytest
from fake_mlflow import FakeMLflow
from test_ontology import serve_dictionary
from trial_lab import ROWS, data, train
from trial_model import trained

import train_model as cmd
from mlflow_rest import Server
from rag_shared.models.inline import parse

@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.test")
    return FakeMLflow()


def test_a_model_is_trained_measured_once_and_recorded_with_its_hashes(tmp_path, server):
    path, out = data(tmp_path), tmp_path / "model.json"
    run_id = train(server, path, out)
    run = server.runs[run_id]
    model = parse(out.read_text())
    assert model.weights in ((-1.0, 0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0)) and model.trained_with.model_dump() == trained("m")
    assert {k: v for k, _, v in run["metrics"]} == {"measure.useful_above": 1.0}
    assert run["tags"].items() >= {"slot": "ranking", "model_sha256": hashlib.sha256(out.read_bytes()).hexdigest(), "data_sha256": json.loads(path.read_text())["sha256"],
                                   "version_code": "c0de", "version_policy": "unknown"}.items()
    assert run["params"].items() >= {"trainer": "trial_trainer:by_weight", "rows_learn": "36", "rows_choose": "12", "rows_measure": "12"}.items()
    assert sorted(name.rpartition("/")[2] for name in server.files) == ["manifest.json", "model.json"]
    assert train(server, path, out) == run_id and len(server.runs) == 1  # 같은 자료와 모델은 한 번


def test_the_dictionary_of_the_server_reaches_the_record(tmp_path, server, monkeypatch):
    version = serve_dictionary(monkeypatch)
    run_id = train(server, data(tmp_path, versions={"code": "c0de", "dictionary": version}), tmp_path / "model.json")
    assert "@" in version and server.runs[run_id]["tags"]["version_dictionary"] == version


def test_a_row_nobody_judged_is_neither_right_nor_wrong():
    rows = [{"useful": True}, {"useful": None}, {"useful": False}, {}]
    assert cmd.judged(rows) == [{"useful": True}, {"useful": False}]


def test_one_group_never_falls_on_two_sides():
    for seed in range(20):
        sides = [{row["group"] for row in part} for part in cmd.split(ROWS, seed)]
        assert not sides[0] & sides[1] and not sides[0] & sides[2] and not sides[1] & sides[2] and all(sides)
    assert cmd.split(ROWS, 1) == cmd.split(ROWS, 1) != cmd.split(ROWS, 2)


@pytest.mark.parametrize("why, changes", [("A급", {"grade_a": 1}), ("A급", {"grade_a": None}), ("grade_a", {"grade_a": ...}), ("해시", {"sha256": "0" * 64}), ("자리", {"slot": "none"}), ("trained_with", {"trained_with": ...})])
def test_wrong_material_stops_before_anything_is_sent(tmp_path, server, why, changes):
    with pytest.raises(SystemExit, match=why):
        train(server, data(tmp_path, **changes), tmp_path / "m.json")
    assert not server.runs and not (tmp_path / "m.json").exists()


def test_rows_without_groups_or_too_few_groups_cannot_be_split(tmp_path, server):
    with pytest.raises(SystemExit, match="묶음 번호"):
        train(server, data(tmp_path, [{"answer": 1}]), tmp_path / "m.json")
    with pytest.raises(SystemExit, match="나눌 수 없습니다"):
        train(server, data(tmp_path, ROWS[:12]), tmp_path / "m.json")


@pytest.mark.parametrize("trainer, why", [("trial_trainer:careless", "모양"), ("trial_trainer:talkative", "글이나"), ("os.path;x", "모듈")])
def test_a_trainer_that_gives_a_wrong_model_or_text_is_stopped(tmp_path, server, trainer, why):
    with pytest.raises(SystemExit, match=why):
        train(server, data(tmp_path), tmp_path / "m.json", trainer)
    assert not server.runs


def test_registering_survives_every_break_and_keeps_the_alias_on_the_newest(tmp_path, server):
    path, client = data(tmp_path), Server(httpx.Client(base_url="http://mlflow.test", transport=server))
    first = client.run_info(train(server, path, tmp_path / "a.json"))
    calls = server.calls
    assert client.register("rag_ranking", first, "model.json", {"slot": "ranking"}) == 1
    needed = server.calls - calls
    server.models.clear()
    for at in range(1, needed + 1):  # 요청마다 한 번씩 끊기고 다시
        server.break_at = server.calls + at
        with pytest.raises(SystemExit):
            client.register("rag_ranking", first, "model.json", {})
        assert client.register("rag_ranking", first, "model.json", {}) == 1 and len(server.models["rag_ranking"]) == 1
        server.models.clear()
    client.register("rag_ranking", first, "model.json", {})
    second = client.run_info(cmd.main(["--trainer", "trial_trainer:by_weight", "--data", str(data(tmp_path, ROWS[3:])), "--out", str(tmp_path / "b.json")], transport=server))
    assert client.register("rag_ranking", second, "model.json", {}) == 2 and server.aliases == {("rag_ranking", "challenger"): 2}
    assert client.register("rag_ranking", first, "model.json", {}) == 1 and server.aliases == {("rag_ranking", "challenger"): 2}
