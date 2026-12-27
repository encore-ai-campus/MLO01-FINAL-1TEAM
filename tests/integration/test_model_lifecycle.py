"""모델이 붙는 길을 처음부터 끝까지 한 번: 표시 → 자료 → 학습 → 평가 → 관문과 등록 → 그림자 → 승인 → 차례가 바뀜 → 되돌리면 처음과 같음.
모델 · MLflow 는 시험용이고 평가의 점수는 지어낸 것. DB · 권한 · 명령은 실제 것."""
import asyncio
import json
from urllib.parse import urlsplit

import pytest
from fake_mlflow import FakeMLflow
from integration_accounts import LOGIN
from integration_common import apply_increment
from requester import headers
from storage_fakes import prepare_folder
from test_answer_feedback import report
from test_answer_record import QUESTION, app_account, rows, set_policy  # noqa: F401
from test_api_search import _requester  # noqa: F401  (autouse 고정물)
from test_model_ranking import clean_models, shadowed  # noqa: F401
from trial_lab import side
from trial_model import chosen, open_slot

import model_gate
import train_model
from rag_pipeline.jobs import __main__ as jobs

ASKED = (QUESTION, "출장비 정산 기한", "출장비 증빙 서류", "정산 기준 문서", "출장비 한도와 정산", "출장 신청과 정산 절차", "정산 증빙 보관")


async def put(client, key, value):
    path, admin = f"/admin/v1/settings/policies/{key}", headers(LOGIN["admin"])
    current = next(item for item in (await client.get("/admin/v1/settings/policies", headers=admin)).json()["items"] if item["key"] == key)
    saved = await client.put(path, headers=admin, json={"version": current["version"], "value": value, "reason": "시험"})
    assert saved.status_code == 200 and saved.json()["sync_details"]["app"] == "synced", saved.text


async def ask(client, conn, question=QUESTION):
    """전 직원 문서만 보는 사람의 답변: (번호 없는 응답, 답변 기록, 번호)."""
    response = await client.post("/api/v1/qa/answers", json={"question": question}, headers=headers(LOGIN["eng"]))
    body = response.json()
    _, kept = await rows(conn, body["trace_id"])
    return {k: v for k, v in body.items() if k != "trace_id"}, json.loads(kept["r"]), body["trace_id"]


def order(run):
    return [c["chunk_id"] for c in run["attempts"][-1]["candidates"]]


async def label_everything(client, conn):
    """검수자는 맨 뒤에 밀린 조각에 답이 있었다고 표시하고, 두 번에 한 번은 맞는 것이 없다고 함."""
    for n, question in enumerate(ASKED):
        _, run, trace_id = await ask(client, conn, question)
        feedback_id = await report(client, trace_id, who="eng", feedback_type="like", question=question)
        done = await client.patch(f"/admin/v1/feedback/{feedback_id}", headers=headers(LOGIN["admin"]), json={"evidence_label": "partial", "useful_chunk_ids": [] if n % 2 else [order(run)[-1]]})
        assert done.status_code == 200, done.text


def pretended(folder, sha):
    """평가 대신 지어낸 결과 셋씩: (지금, 후보)."""
    paths = {}
    for name, model in (("now", None), ("candidate", sha)):
        side(folder, name)
        paths[name] = [folder / f"{name}.{kind}.json" for kind in ("retrieval", "qa", "ragas")]
        for path in paths[name]:
            result = json.loads(path.read_text())
            result["meta" if "ragas" in path.name else "config"]["model_sha256"] = model
            path.write_text(json.dumps(result))
    return paths["now"], paths["candidate"]


async def lifecycle(client, conn, monkeypatch, folder, *, evaluate, transport):
    app = client._transport.app
    dsn = urlsplit(app.state.cfg.database_url)
    as_pipe = dsn._replace(netloc=f"rag_pipeline@{dsn.hostname}:{dsn.port}").geturl()
    await apply_increment(conn, "20261221_01_rag_app_feedback_ontology_update")
    first, by_rule, _ = await ask(client, conn)
    # 표시 → 자료
    await label_everything(client, conn)
    await put(client, "training_data", {"enabled": True})
    with monkeypatch.context() as env:
        for name, value in {"DATABASE_URL": as_pipe, "RAW_BUCKET": "raw", "TRAINING_STORE": f"file://{folder / 'store'}", "EMBED_MODEL": app.state.cfg.embed_model}.items():
            env.setenv(name, value)
        assert await asyncio.to_thread(jobs.main, ["build_training_data"]) == 0
        (manifest,) = folder.glob("store/training/ranking/*/manifest.json")
        # 학습 → 평가 → 관문
        model = folder / "model.json"
        run_id = await asyncio.to_thread(train_model.main, ["--trainer", "trial_trainer:by_weight", "--data", str(manifest), "--out", str(model)], transport=transport)
        now, candidate = await evaluate(folder, model)
        code = await model_gate.main(["--slot", "ranking", "--run", run_id, "--model", str(model), "--data", str(manifest), "--now", *map(str, now), "--candidate", *map(str, candidate)], transport=transport)
        assert code == 0
    row = await conn.fetchrow("SELECT version, sha256 FROM model_artifact")
    made = dict(row)
    assert (await ask(client, conn))[0] == first  # 등록만으로는 바뀌지 않음
    # 그림자
    await put(client, "model_ranking", chosen() | {"shadow": made})
    answer, run, _ = await ask(client, conn)
    assert answer == first and order(run) == order(by_rule) and None not in shadowed(run) and run["versions"]["policy"]["model_ranking_shadow"] == made["version"]
    # 승인
    await put(client, "model_ranking", chosen() | {"champion": made})
    _, run, _ = await ask(client, conn)
    assert order(run) != order(by_rule) and sorted(order(run)) == sorted(order(by_rule)) and run["versions"]["policy"]["model_ranking_champion"] == made["version"]
    # 되돌리기
    await put(client, "model_ranking", chosen())
    answer, run, _ = await ask(client, conn)
    assert answer == first and order(run) == order(by_rule)
    assert await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'policy_update' AND detail_json ->> 'key' = 'model_ranking'") >= 3
    return manifest, made


@pytest.fixture
def folder_store(monkeypatch, tmp_path):
    open_slot(monkeypatch)
    prepare_folder(tmp_path / "store", "training")
    return tmp_path


def test_the_whole_way_once(clean_models, monkeypatch, folder_store):  # noqa: F811
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.test")
    server = FakeMLflow()

    async def evaluate(folder, model):
        return pretended(folder, train_model.file_sha256(model))

    async def run(client, conn):
        await lifecycle(client, conn, monkeypatch, folder_store, evaluate=evaluate, transport=server)
        await conn.execute("DELETE FROM system_setting WHERE setting_key = 'training_data'")
        sent = json.dumps([[r["tags"], r["params"]] for r in server.runs.values()] + [server.files], ensure_ascii=False)
        assert not [w for w in (*ASKED, "T-ALL", "T-PUB", "qa-", "::") if w in sent]  # 질문 · 문서 · 답변의 번호가 MLflow 에 없음
    clean_models(run)
