"""평가 결과를 MLflow 에 올리는 명령. 서버는 REST API 를 흉내 낸 가짜(mlflow 패키지 없이 돎)."""
import copy
import hashlib
import json

import httpx
import pytest

import log_eval_to_mlflow as cmd
import test_eval_qa
import test_eval_ragas
import test_eval_retrieval
from eval_ragas import REFERENCE_NOTE
from rag_api.shared.llm import LLMFailed

RETRIEVAL = {
    "config": {"rrf_k": 60, "expansion": False, "ontology_expansion_limit": 5, "vector_channel_enabled": True, "embed_model": "m",
               "dict_version": "v1.2", "code_sha": "c0de", "database_target": ["postgresql", "db.internal", 5432, "ab"],
               "started_at": "2026-12-11T02:58:03+09:00", "finished_at": "2026-12-11T03:06:15+09:00"},
    "summary": {"today": "2026-12-11", "reachable": 87, "leaks": 0, "latency_ms": {"p50": 383.9, "p95": 774.1, "max": 815.9},
                "hybrid": {"all": {"recall5": 0.918}, "reachable": {"recall5": 0.987}}, "acl_003": None, "unreachable": ["Q9"]},
    "questions": [{"id": "Q1", "category": "insufficient_evidence", "insufficient": True, "top_docs": ["LAW-COMMON-043"]},
                  {"id": "Q2", "category": "insufficient_evidence", "insufficient": False, "top_docs": []},
                  {"id": "Q3", "category": "acl_block", "insufficient": False, "top_docs": []}],
}
QA = {
    "config": {"llm_model": "m", "generation_origin": ["https", "llm.internal", 443], "prompt_sha": "aa", "answers_sha": "bb",
               "app_pipe_sync_ca_file": "/etc/ca.pem", "request_options": {"thinking": {"type": "disabled"}}},
    "summary": {"ok": True, "must": {"leaks": 0, "r3_diff_from_stage1": []}, "abstention": {"recall": 1.0},
                "table": {"insufficient_evidence": {"n": 25, "correct": 18},  # 7개는 대체 응답
                          "answer_with_citation(benchmark)": {"n": 4}}, "latency_s": {"p50": 2.55, "llm_p50": None}},
    "questions": [{"id": "Q1", "sent": ["A::v1.0::1"], "llm": {"answerable": True, "citations": [["E1"]]}}],
}
RAGAS = {
    "meta": {"judge_model": "m", "metrics": ["faithfulness", "context_recall"], "reference_note": REFERENCE_NOTE, "limit": None,
             "answers_sha": "bb"},
    "counts": {"evaluated": 86}, "overall": {"faithfulness": 0.8708, "context_recall": None}, "valid_counts": {"faithfulness": 86},
    "by_behavior": {"insufficient_evidence": {"n": 1, "faithfulness": 0.7692}}, "items": [{"id": "Q1", "point_hits": [True]}],
}


class FakeMLflow(httpx.MockTransport):
    """쓰는 API 만 흉내. 진짜처럼 같은 (이름 · 시각 · 값)의 점수는 한 줄이고, 같은 이름의 설정을 다른 값으로 바꾸지 못함."""

    def __init__(self):
        super().__init__(self.handle)
        self.experiments, self.runs, self.files, self.calls, self.break_at = {}, {}, {}, 0, None
        self.root = "mlflow-artifacts:/experiments"

    def handle(self, request):
        self.calls += 1
        if self.calls == self.break_at:
            raise httpx.ReadError("끊김")
        path = request.url.path.removeprefix("/api/2.0/")
        if path.startswith("mlflow-artifacts/artifacts/"):
            self.files[path.removeprefix("mlflow-artifacts/artifacts/")] = json.loads(request.content)
            return httpx.Response(200, json={})
        body = json.loads(request.content) if request.content else dict(request.url.params)
        return getattr(self, path.replace("mlflow/", "").replace("/", "_").replace("-", "_"))(body)

    def experiments_get_by_name(self, body):
        if body["experiment_name"] not in self.experiments:
            return httpx.Response(404, json={"error_code": "RESOURCE_DOES_NOT_EXIST"})
        return httpx.Response(200, json={"experiment": {"experiment_id": self.experiments[body["experiment_name"]]}})

    def experiments_create(self, body):
        self.experiments[body["name"]] = str(len(self.experiments) + 1)
        return httpx.Response(200, json={"experiment_id": self.experiments[body["name"]]})

    def runs_search(self, body):
        sha = body["filter"].split("'")[1]
        found = [r for r in self.runs.values() if r["tags"]["result_sha256"] == sha and r["info"]["experiment_id"] in body["experiment_ids"]]
        return httpx.Response(200, json={"runs": [{"info": r["info"]} for r in found]} if found else {})

    def runs_create(self, body):
        info = {"run_id": f"r{self.calls}", "experiment_id": body["experiment_id"], "status": "RUNNING", "start_time": body["start_time"]}
        info["artifact_uri"] = f"{self.root}/{info['run_id']}/artifacts"
        self.runs[info["run_id"]] = {"info": info, "tags": {t["key"]: t["value"] for t in body["tags"]}, "params": {}, "metrics": set()}
        return httpx.Response(200, json={"run": {"info": info}})

    def runs_log_batch(self, body):
        run = self.runs[body["run_id"]]
        assert len(body.get("params", [])) <= 100 and len(body.get("tags", [])) <= 100 and len(body.get("metrics", [])) <= 1000
        for p in body.get("params", []):
            assert run["params"].setdefault(p["key"], p["value"]) == p["value"]
        run["tags"] |= {t["key"]: t["value"] for t in body.get("tags", [])}
        run["metrics"] |= {(m["key"], m["timestamp"], m["value"]) for m in body.get("metrics", [])}
        return httpx.Response(200, json={})

    def runs_update(self, body):
        self.runs[body["run_id"]]["info"] |= {"status": body["status"], "end_time": body["end_time"]}
        return httpx.Response(200, json={})


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.test")
    return FakeMLflow()


def write(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def only_run(server):
    """끝난 기록은 하나뿐이어야 함. 끊긴 기록은 옆에 남아 있을 수 있음."""
    [run] = [r for r in server.runs.values() if r["info"]["status"] == "FINISHED"]
    metrics = {key: value for key, _, value in run["metrics"]}
    assert len(metrics) == len(run["metrics"])  # 이름마다 한 줄
    return run, metrics


def test_retrieval_uses_the_agreed_names_and_marks_what_is_missing(tmp_path, server):
    path = write(tmp_path / "exp2.json", RETRIEVAL)
    cmd.main([path], transport=server)
    run, metrics = only_run(server)
    assert metrics == {
        "leaks": 0, "reachable": 87, "latency_ms.p50": 383.9, "latency_ms.p95": 774.1, "latency_ms.max": 815.9,
        "hybrid.all.recall5": 0.918, "hybrid.reachable.recall5": 0.987,
        "core_recall_at_5": 0.987, "core_question_count": 87, "acl_violation_count": 0,
        "negative_reject_rate": 0.5, "negative_question_count": 2,
        "search_latency_p50_ms": 383.9, "search_latency_p95_ms": 774.1}
    assert run["params"] == {
        "exp_id": "exp2", "channel_mode": "hybrid", "rrf_k": "60", "expansion_limit": "5", "dict_version": "v1.2",
        "hnsw_iterative_scan": "unknown", "hnsw_max_scan_tuples": "unknown", "include_benchmark": "unknown",
        "embed_model_rev": "unknown", "embed_model": "m", "vector_channel_enabled": "True", "ontology_expansion_enabled": "False"}
    assert run["tags"]["code_sha"] == "c0de" and run["tags"]["dict_version"] == "v1.2" and run["tags"]["golden_sha"] == "unknown"
    assert run["tags"]["result_sha256"] == hashlib.sha256((tmp_path / "exp2.json").read_bytes()).hexdigest()
    assert run["info"]["end_time"] - run["info"]["start_time"] == 492_000  # 올린 시각이 아니라 평가가 끝난 시각
    assert set(server.experiments) == {"rag_eval_retrieval"}
    [saved] = server.files.values()
    assert saved["summary"] == RETRIEVAL["summary"] and saved["questions"] == RETRIEVAL["questions"]
    assert "db.internal" not in str(run) + str(saved)


def test_answers_and_their_judging_are_joined_by_the_answer_file(tmp_path, server):
    cmd.main([write(tmp_path / "qa.json", QA), write(tmp_path / "ragas.json", RAGAS)], transport=server)
    qa, ragas = server.runs.values()
    assert qa["tags"]["answers_sha"] == ragas["tags"]["answers_sha"] == "bb"
    assert {k: v for k, _, v in qa["metrics"]} == {
        "ok": 1, "must.leaks": 0, "abstention.recall": 1, "table.insufficient_evidence.n": 25,
        "table.insufficient_evidence.correct": 18, "table.answer_with_citation_benchmark_.n": 4, "latency_s.p50": 2.55,
        "acl_violation_count": 0, "negative_reject_rate": 0.72, "negative_question_count": 25}
    assert {k: v for k, _, v in ragas["metrics"]} == {
        "faithfulness": 0.8708, "counts.evaluated": 86, "valid_counts.faithfulness": 86,
        "by_behavior.insufficient_evidence.n": 1, "by_behavior.insufficient_evidence.faithfulness": 0.7692}
    assert qa["params"]["request_options.thinking.type"] == "disabled" and ragas["params"]["metrics"] == "faithfulness,context_recall"
    assert "llm.internal" not in str(server.runs) + str(server.files) and "ca.pem" not in str(server.runs) + str(server.files)


def places(value, at=""):
    """글자 값이 든 칸의 자리."""
    if isinstance(value, dict):
        return {p for k, v in value.items() for p in places(v, f"{at}.{k}" if at else k)}
    if isinstance(value, list):
        return {p for v in value for p in places(v, f"{at}[]")}
    return {at} if isinstance(value, str) else set()


def test_what_the_three_scripts_write_today_is_accepted(tmp_path, monkeypatch):
    """평가 스크립트의 시험이 남긴 결과를 그대로 읽음: 글자 칸을 새로 더하고 `TEXT_FIELDS` 에 적지 않으면 여기서 걸림."""
    tmp = {kind: tmp_path / kind for kind in ("retrieval", "qa", "ragas")}
    for path in tmp.values():
        path.mkdir()
    test_eval_retrieval.test_result_says_which_code_data_and_dictionary_it_ran_on(tmp["retrieval"], monkeypatch)
    evaluation = test_eval_qa.fake_evaluation(tmp["qa"], monkeypatch, {"Q1": "정산 기한", "Q2": "법인카드 정산", "N1": "구내식당 메뉴"})
    evaluation.reply = lambda nth: "정산 기한은 5일입니다." if nth == 1 else LLMFailed("LLM_TIMEOUT", "timeout")
    evaluation.run()
    test_eval_ragas.test_evaluate_file_excludes_grade_a_caches_and_writes_text_free_summary(tmp["ragas"])
    files = [tmp["retrieval"] / "out.json", tmp["qa"] / "out.json", tmp["ragas"] / "ragas_summary.json"]
    qa = json.loads(files[1].read_text(encoding="utf-8"))  # 줄의 모양이 다른 것을 모두: 답변 · 대체 응답 · 근거 부족 · 이어 묻기
    assert [q["result"] for q in qa["questions"]] == ["answered", "fallback_excerpts", "insufficient_evidence"]
    assert qa["summary"]["follow_up"]["pairs"] == 2
    results = [cmd.read_result(file) for file in files]
    assert [r.kind for r in results] == ["retrieval", "qa", "ragas"]
    assert all(r.tags["code_sha"] != "unknown" and r.metrics for r in results)
    assert {k for r in results for k, v in r.tags.items() if v == "unknown"} == {"embed_model_rev", "golden_sha", "transfer_policy_sha256"}
    left_out = [places(json.loads(file.read_text(encoding="utf-8"))) - places(r.document) for file, r in zip(files, results)]
    assert left_out == [set(), {"config.generation_origin[]", "config.database_target[]", "config.embedding_target[]",
                                "config.app_pipe_sync_origin", "config.app_pipe_sync_ca_file"}, set()]
    assert all(r.left_out == [] for r in results)
    # 위의 시험 자료에는 비어 있는 칸: 회사가 더한 조건의 이름과, 막지 못한 · 잘못 막은 문항의 번호
    piece = {"config": {"answer_evidence": {"checks": [{"piece": "official_documents", "min": 1}]}}}
    blocked = {"summary": {"r3": {"acl_block": {"missed": ["GQA-ACL-001"]}, "wrongly_blocked": ["GQA-STD-008"]}}}
    assert cmd.Screen("qa").keep(piece) == piece and cmd.Screen("retrieval").keep(piece | blocked) == piece | blocked


def test_file_goes_where_the_server_says(tmp_path, server):
    path = write(tmp_path / "a.json", RETRIEVAL)
    cmd.main([path], transport=server)
    assert list(server.files) == [f"experiments/{only_run(server)[0]['info']['run_id']}/artifacts/result.json"]
    for root in ("s3://bucket", "/srv/mlruns", "mlflow-artifacts://other.test/x"):
        elsewhere = FakeMLflow()
        elsewhere.root = root
        with pytest.raises(SystemExit, match="artifacts-destination"):
            cmd.main([path], transport=elsewhere)
        assert not elsewhere.files and all(r["info"]["status"] == "RUNNING" for r in elsewhere.runs.values())


def test_old_result_without_config_is_uploaded_with_unknown_tags(tmp_path, server):
    cmd.main([write(tmp_path / "old.json", {k: v for k, v in RETRIEVAL.items() if k != "config"})], transport=server)
    run, metrics = only_run(server)
    assert metrics["core_recall_at_5"] == 0.987
    assert {run["tags"][k] for k in cmd.SEARCH_TAGS} == {"unknown"}
    assert run["info"]["start_time"] == run["info"]["end_time"] == 1796914800000  # summary.today 의 한국 0시


def test_same_result_twice_is_one_run(tmp_path, server):
    path = write(tmp_path / "a.json", RETRIEVAL)
    cmd.main([path, path], transport=server)
    before = copy.deepcopy(server.runs)
    cmd.main([write(tmp_path / "renamed.json", RETRIEVAL)], transport=server)
    assert server.runs == before and len(server.runs) == 1


@pytest.mark.parametrize("name", ["a.json", "renamed.json"])
def test_broken_upload_is_finished_by_running_again(name, tmp_path, server, capsys):
    """설정까지 올라간 뒤 이름이 바뀌어도(exp_id 가 달라짐) 끝남. 끊긴 기록은 그대로 남고 번호를 알림."""
    path, again_path = (write(tmp_path / n, RETRIEVAL) for n in ("a.json", name))
    cmd.main([again_path], transport=server)
    whole, steps = only_run(server)[0], server.calls
    for step in range(1, steps + 1):
        again = FakeMLflow()
        again.break_at = step
        with pytest.raises(SystemExit, match="다시 부르면 됩니다"):
            cmd.main([path], transport=again)
        left = copy.deepcopy(again.runs)
        assert all(r["info"]["status"] == "RUNNING" for r in left.values())
        capsys.readouterr()
        cmd.main([again_path], transport=again)
        run, said = only_run(again)[0], capsys.readouterr().out
        assert len(again.runs) == len(left) + 1 and left.items() <= again.runs.items()
        assert ("끝나지 않은 기록" in said) == bool(left) and all(run_id in said for run_id in left)
        assert {k: run[k] for k in ("params", "tags", "metrics")} == {k: whole[k] for k in ("params", "tags", "metrics")}


def test_run_someone_else_is_uploading_is_left_alone(tmp_path, server, capsys):
    """올리는 중인 기록과 끊긴 기록은 서버에서 똑같이 RUNNING 이라 가를 수 없음."""
    path = write(tmp_path / "a.json", RETRIEVAL)
    server.break_at = 6  # 설정까지 올리고 멈춘 때
    with pytest.raises(SystemExit):
        cmd.main([path], transport=server)
    [(theirs, before)] = copy.deepcopy(server.runs).items()
    assert before["params"]
    cmd.main([path], transport=server)
    assert server.runs[theirs] == before and only_run(server)[0]["info"]["run_id"] != theirs
    said = capsys.readouterr().out
    assert theirs in said and "mlflow.test" not in said
    # 끝난 기록과 함께 있으면 새로 올리지 않음
    both = copy.deepcopy(server.runs)
    cmd.main([path], transport=server)
    said = capsys.readouterr().out
    assert server.runs == both and "이미 있음" in said and theirs in said


@pytest.mark.parametrize("text", ["{", '{"summary": {"must": {"leaks": NaN}}, "questions": []}', "[]", '{"a": 1}',
                                  '{"summary": {"hybrid": {}}, "questions": []}', '{"key": 1}\n{"key": 2}'])
def test_wrong_file_stops_everything_before_sending(text, tmp_path, server):
    bad = tmp_path / "bad.json"
    bad.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit, match="^2번째 파일"):
        cmd.main([write(tmp_path / "good.json", RETRIEVAL), str(bad)], transport=server)
    assert server.calls == 0


@pytest.mark.parametrize("head, extra", [
    ("summary", '"big": 1e999'), ("summary", '"big": 1' + "0" * 400), ("summary", '"x": {"%s": {"%s": 1}}' % ("a" * 150, "b" * 150)),
    ("config", '"a(b)": 1'), ("summary", '"a(b)": 1, "a_b_": 2'), ("summary", '"x.y": 1, "x": {"y": 2}'),
    ("summary", '"core_recall_at_5": 1'), ("config", '"expansion": true, "ontology_expansion_enabled": false')])
def test_what_the_server_would_refuse_or_lose_stops_before_sending(head, extra, tmp_path, server):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(RETRIEVAL).replace(f'"{head}": {{', f'"{head}": {{{extra}, ', 1).replace('"expansion": false, ', "", 1))
    with pytest.raises(SystemExit, match="^2번째 파일"):
        cmd.main([write(tmp_path / "good.json", RETRIEVAL), str(bad)], transport=server)
    assert server.calls == 0


@pytest.mark.parametrize("extra", [
    {"question": "Q"}, {"answer_text": "yes"}, {"contexts": []}, {"note": "법인카드"}, {"note": "due in 5 days"},
    {"note": "a\nb"}, {"note": "https://llm.internal/v1"}, {"note": "x" * 201}, {"정산 기한은 5일": 1}, {"Question": "Overtime"},
    {"note": "10.0.3.7"}, {"note": "10.0.3.7:5432"}, {"note": "llm.internal:8000/v1"}, {"note": "sk-ant-api03-AAAA"},
    {"p50": {"llm.internal:8000": 1.0}}, {"answerText": "Yes"}, {"context": "Yes"}, {"note": "Yes"}, {"a": {"b": [{"c": "Yes"}]}},
    {"scores": ["Yes"]}, {"id": ["Yes"]}, {"id": {"note": "Yes"}}, {"id": "법인카드"}])
def test_file_with_text_or_address_is_refused_without_repeating_it(extra, tmp_path, server):
    """적어 둔 칸이 아니면 글자 값은 짧은 영문이라도 거절. 적어 둔 칸도 값은 검사."""
    good = write(tmp_path / "good.json", RETRIEVAL)
    for payload, rows in ((RETRIEVAL, "questions"), (QA, "questions"), (RAGAS, "items"), (QA, "summary")):
        more = {**payload[rows], **extra} if rows == "summary" else [*payload[rows], {"id": "Q8", **extra}]
        with pytest.raises(SystemExit) as stopped:
            cmd.main([good, write(tmp_path / "leak.json", {**payload, rows: more})], transport=server)
        said = str(stopped.value)
        assert said.startswith("2번째 파일") and rows in said
        assert not any(text in said for text in ("법인카드", "due in", "llm.internal", "10.0.3", "sk-", "xxx", "정산", "Yes", "leak", str(tmp_path)))
    assert server.calls == 0


def test_refusal_names_the_place(tmp_path, server):
    for extra, place in (({"llm": {"note": "Yes"}}, "questions[].llm.note"), ({"llm": {"메모": 1}}, "questions[].llm")):
        with pytest.raises(SystemExit) as stopped:
            cmd.main([write(tmp_path / "a.json", {**QA, "questions": [extra]})], transport=server)
        assert f"({place})" in str(stopped.value) and "메모" not in str(stopped.value)


def test_unlisted_text_in_settings_is_left_out_and_named(tmp_path, server, capsys):
    mark = "SAMPLEVALUE"
    config = {"apiKey": mark, "account": mark, "baseUrl": mark, "dbUserName": mark, "API-Key": mark, "context": mark, "memo": f"글 {mark}",
              "hosts2": [1, [mark]], "nested": {"accessToken": mark, "label": mark, "size": 3}, "rows": [{"n": 1, "label": mark}],
              "apiToken": 987654321, "account_no": 987654321, "llm_model": "m2", "window": [1, 2]}
    for payload, section in ((RETRIEVAL, "config"), (QA, "config"), (RAGAS, "meta")):
        path = write(tmp_path / f"{section}-{len(server.runs)}.json", {**payload, section: payload[section] | config})
        cmd.main([path], transport=server)
        said = capsys.readouterr()
        assert mark not in said.out + said.err and "글" not in said.out.replace("글자", "")
        named = {"context", "memo", "hosts2", "nested.label", "rows"} | ({"llm_model"} if payload is not QA else set())
        assert all(f"{section}.{name}" in said.out for name in named)
    assert mark not in str(server.runs) + str(server.files) and "987654321" not in str(server.runs) + str(server.files)
    for run in server.runs.values():
        assert (run["params"]["nested.size"], run["params"]["window"]) == ("3", "1,2")


def test_new_score_needs_no_list(tmp_path, server):
    more = {"new_score": 0.5, "nested": {"new_flag": True, "by": [1, 2]}}
    cmd.main([write(tmp_path / "a.json", {**QA, "summary": QA["summary"] | more, "questions": [{"id": "Q1", **more}]})], transport=server)
    _, metrics = only_run(server)
    [saved] = server.files.values()
    assert metrics["new_score"] == 0.5 and metrics["nested.new_flag"] == 1 and saved["questions"] == [{"id": "Q1", **more}]


def test_file_name_is_checked_too_and_not_repeated(tmp_path, server):
    with pytest.raises(SystemExit, match="^1번째 파일: 파일 이름") as stopped:
        cmd.main([write(tmp_path / "출장비 한도는 얼마인가요.json", RETRIEVAL)], transport=server)
    assert "출장비" not in str(stopped.value) and server.calls == 0


@pytest.mark.parametrize("config", [{"started_at": "SAMPLEVALUE"}, {"finished_at": "SAMPLEVALUE", "started_at": "2026-12-11T02:58:03+09:00"}])
def test_errors_of_the_library_are_said_by_kind_only(config, tmp_path, server):
    """`fromisoformat` 의 오류에는 값이, `OSError` 의 글에는 경로가 들어 있음."""
    with pytest.raises(SystemExit, match="ValueError") as stopped:
        cmd.main([write(tmp_path / "a.json", {**RETRIEVAL, "config": config})], transport=server)
    assert "SAMPLEVALUE" not in str(stopped.value)
    with pytest.raises(SystemExit, match="^1번째 파일.*FileNotFoundError") as stopped:
        cmd.main([str(tmp_path / "SAMPLEVALUE.json")], transport=server)
    assert "SAMPLEVALUE" not in str(stopped.value) and str(tmp_path) not in str(stopped.value) and server.calls == 0


def test_address_and_account_columns_are_left_out_and_the_rest_stays(tmp_path, server):
    out = {"db_host": "a", "HOST": "a", "llm_server": ["a", 443], "endpoint": "a", "tracking_uri": "a", "dsn": "a", "redis_addr": "a",
           "db_user": "a", "db_password": "a", "llm_api_key": "a", "token": "a", "client_secret": "a", "url": "a", "LLM_BASE_URL": "a"}
    kept = {"embed_max_tokens": 1024, "ontology_expansion_max_tokens": 20, "qa_rewrite_max_tokens": 128, "llm_model": "qwen3:14b",
            "transfer_policy_status": "loaded", "verify_long_interval_chapters": "ch01"}
    rows = [{"id": "Q1", "key": "main:GQA-ACL-001", "sent": ["A::v1.0::1", "LAW-COMMON-043::v2025.1::c012"]}]
    path = write(tmp_path / "a.json", {**QA, "config": out | kept, "questions": rows})
    cmd.main([path], transport=server)
    run, _ = only_run(server)
    [saved] = server.files.values()
    assert saved["config"] == kept and saved["questions"] == rows
    assert not run["params"].keys() & {k.split(".")[0] for k in out}
    assert kept.keys() <= run["params"].keys()


def test_missing_server_address_is_named(tmp_path, monkeypatch):
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    with pytest.raises(SystemExit, match="MLFLOW_TRACKING_URI"):
        cmd.main([write(tmp_path / "a.json", RETRIEVAL)])


@pytest.mark.parametrize("answer, said", [
    (httpx.ConnectError("refused"), "닿지 못했습니다"), (httpx.Response(500, text="boom"), "거절했습니다"),
    (httpx.Response(500, json={"error_code": "TEMPORARILY_UNAVAILABLE", "message": "connection to 10.0.3.7 port 5432 failed"}),
     "TEMPORARILY_UNAVAILABLE"),
    (httpx.Response(200, text="<html>"), "응답이 아닙니다")])
def test_server_trouble_is_said_without_the_address(answer, said, tmp_path, monkeypatch):
    def handler(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://user:pw-secret@mlflow.test")
    with pytest.raises(SystemExit, match=said) as stopped:
        cmd.main([write(tmp_path / "a.json", RETRIEVAL)], transport=httpx.MockTransport(handler))
    assert not any(word in str(stopped.value) for word in ("pw-secret", "mlflow.test", "10.0.3.7", "5432"))


@pytest.mark.parametrize("uri", ["http://user:pw/secret@mlflow.test", "http://user:pw#secret@mlflow.test"])
def test_wrong_address_is_said_without_the_password(uri, tmp_path, monkeypatch):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    with pytest.raises(SystemExit, match="MLFLOW_TRACKING_URI") as stopped:
        cmd.main([write(tmp_path / "a.json", RETRIEVAL)])
    assert "pw" not in str(stopped.value)
