"""MLflow REST API 의 흉내(mlflow 패키지 없이). 쓰는 것만."""
import json
import re

import httpx


class FakeMLflow(httpx.MockTransport):
    """쓰는 API 만 흉내. 진짜처럼 같은 (이름 · 시각 · 값)의 점수는 한 줄이고, 같은 이름의 설정을 다른 값으로 바꾸지 못함."""

    def __init__(self):
        super().__init__(self.handle)
        self.experiments, self.runs, self.files, self.calls, self.break_at = {}, {}, {}, 0, None
        self.models: dict[str, list[dict]] = {}
        self.aliases: dict[tuple[str, str], int] = {}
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
        key, sha = body["filter"].removeprefix("tags.").rstrip("'").split(" = '")
        found = [r for r in self.runs.values() if r["tags"].get(key) == sha and r["info"]["experiment_id"] in body["experiment_ids"]]
        return httpx.Response(200, json={"runs": [{"info": r["info"]} for r in found]} if found else {})

    def runs_create(self, body):
        info = {"run_id": f"{self.calls:032x}", "experiment_id": body["experiment_id"], "status": "RUNNING", "start_time": body["start_time"]}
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

    def runs_delete(self, body):
        assert self.runs.pop(body["run_id"])["info"]["status"] != "FINISHED"
        return httpx.Response(200, json={})

    def runs_update(self, body):
        self.runs[body["run_id"]]["info"] |= {"status": body["status"], "end_time": body["end_time"]}
        return httpx.Response(200, json={})

    def runs_get(self, body):
        run = self.runs[body["run_id"]]
        return httpx.Response(200, json={"run": {"info": run["info"], "data": {"tags": [{"key": k, "value": v} for k, v in run["tags"].items()]}}})

    # 등록소: 있는 이름을 다시 만들면 400, 판은 부를 때마다 새로 생기고 별명은 덮어씀(3.18.2 에서 확인)
    def registered_models_get(self, body):
        return httpx.Response(200 if body["name"] in self.models else 404, json={"registered_model": {"name": body["name"]}})

    def registered_models_create(self, body):
        if body["name"] in self.models:
            return httpx.Response(400, json={"error_code": "RESOURCE_ALREADY_EXISTS"})
        self.models[body["name"]] = []
        return httpx.Response(200, json={})

    def model_versions_search(self, body):
        name, *run = re.findall(r"'([^']*)'", body["filter"])
        found = [v for v in self.models[name] if not run or v["run_id"] == run[0]]
        return httpx.Response(200, json={"model_versions": found} if found else {})

    def model_versions_create(self, body):
        assert body["source"].startswith(self.runs[body["run_id"]]["info"]["artifact_uri"] + "/")
        made = {"name": body["name"], "version": str(len(self.models[body["name"]]) + 1), "run_id": body["run_id"], "tags": body["tags"]}
        self.models[body["name"]].append(made)
        return httpx.Response(200, json={"model_version": made})

    def registered_models_alias(self, body):
        self.aliases[body["name"], body["alias"]] = int(body["version"])
        return httpx.Response(200, json={})
