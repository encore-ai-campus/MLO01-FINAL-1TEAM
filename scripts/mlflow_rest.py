"""MLflow 서버를 공식 REST API 로 부르는 부분. 평가 올리기 · 학습 · 관문이 같이 씁니다. MLflow 패키지는 필요 없습니다.

환경 변수: MLFLOW_TRACKING_URI(예: http://127.0.0.1:5000)
"""
import os
import re
from collections.abc import Mapping
from typing import NamedTuple

import httpx

BATCH = {"params": 100, "tags": 100, "metrics": 1000}  # runs/log-batch 한 번의 상한(MLflow REST API 문서)
CHALLENGER = "challenger"  # 관문을 지난 가장 새 판. `champion` 은 쓰지 않음: 지금 쓰는 판은 DB 설정 하나만 답함


class Run(NamedTuple):
    """기록 하나. `key` 는 같은 것을 두 번 올리지 않게 찾는 태그."""
    experiment: str
    name: str
    key: tuple[str, str]
    start_ms: int
    end_ms: int
    params: Mapping[str, str]
    metrics: Mapping[str, float]
    tags: Mapping[str, str]
    files: Mapping[str, bytes]


def pairs(values: Mapping) -> list[dict]:
    return [{"key": k, "value": v} for k, v in values.items()]


class Server:
    def __init__(self, client: httpx.Client):
        self.client = client

    def call(self, method: str, path: str, *, missing_ok: bool = False, **kwargs) -> dict | None:
        try:
            r = self.client.request(method, f"/api/2.0/{path}", **kwargs)
        except httpx.HTTPError as e:  # 주소에 계정이 들 수 있어 주소는 적지 않음
            raise SystemExit(f"MLflow 서버에 닿지 못했습니다({type(e).__name__}). 다시 부르면 됩니다") from None
        if missing_ok and r.status_code == 404:
            return None
        if not r.is_success:
            code = re.search(r'"error_code": *"([A-Z_]+)"', r.text)  # 답의 글에는 서버의 DB 주소가 들 수 있음
            raise SystemExit(f"MLflow 가 거절했습니다({path} {r.status_code} {code[1] if code else ''}). 까닭은 서버의 로그에 있습니다")
        try:
            return r.json() if r.content else {}
        except ValueError:
            raise SystemExit(f"MLflow 의 응답이 아닙니다({path}). MLFLOW_TRACKING_URI 를 확인하세요") from None

    def experiment(self, name: str) -> str:
        found = self.call("GET", "mlflow/experiments/get-by-name", params={"experiment_name": name}, missing_ok=True)
        if found:
            return found["experiment"]["experiment_id"]
        return self.call("POST", "mlflow/experiments/create", json={"name": name})["experiment_id"]

    def upload(self, run: Run) -> tuple[str, str]:
        """run 의 번호와 한 일. 이미 끝까지 올라간 것은 건드리지 않음."""
        experiment, (key, value) = self.experiment(run.experiment), run.key
        # shortcut: 같은 파일을 동시에 두 곳에서 올리면 끝난 기록이 둘 남을 수 있음, 여러 사람이 자동으로 올리게 되면 서버 쪽 잠금으로
        found = [r["info"] for r in self.call("POST", "mlflow/runs/search", json={
            "experiment_ids": [experiment], "filter": f"tags.{key} = '{value}'"}).get("runs", [])]
        unfinished = [info["run_id"] for info in found if info["status"] != "FINISHED"]
        if unfinished:  # 올린 설정은 바꿀 수 없어 이어 쓰지 않음
            print(f"{run.name}: 끝나지 않은 기록이 있습니다({', '.join(unfinished)}). 올리는 중인 것이 아니면 MLflow 에서 지우세요", flush=True)
        for info in found:
            if info["status"] == "FINISHED":
                return info["run_id"], "이미 있음"
        info = self.call("POST", "mlflow/runs/create", json={
            "experiment_id": experiment, "run_name": run.name, "start_time": run.start_ms, "tags": pairs({key: value})})["run"]["info"]
        self._log(info, run)
        return info["run_id"], "올림"

    def _log(self, info: dict, run: Run) -> None:
        folder = info["artifact_uri"].removeprefix("mlflow-artifacts:/")
        if folder.startswith("/") or folder == info["artifact_uri"]:
            raise SystemExit("MLflow 서버가 파일을 대신 받는 방식(--artifacts-destination)이 아닙니다. 서버의 저장 자리를 확인하세요")
        items = {"params": pairs(run.params), "tags": pairs(run.tags),
                 "metrics": [{"key": k, "value": v, "timestamp": run.start_ms, "step": 0} for k, v in run.metrics.items()]}
        for field, rows in items.items():
            for i in range(0, len(rows), BATCH[field]):
                self.call("POST", "mlflow/runs/log-batch", json={"run_id": info["run_id"], field: rows[i:i + BATCH[field]]})
        for name, content in run.files.items():
            self.call("PUT", f"mlflow-artifacts/artifacts/{folder}/{name}", content=content)
        self.call("POST", "mlflow/runs/update", json={"run_id": info["run_id"], "status": "FINISHED", "end_time": run.end_ms})

    def run_info(self, run_id: str) -> dict:
        """기록의 info 와 태그."""
        run = self.call("GET", "mlflow/runs/get", params={"run_id": run_id})["run"]
        return run["info"] | {"tags": {t["key"]: t["value"] for t in run["data"].get("tags", [])}}

    def next_version(self, name: str, run_id: str) -> int | None:
        """이 기록을 등록하면 받을 번호. 이미 등록한 기록은 그 판을 그대로 쓰므로 None."""
        if self.call("GET", "mlflow/registered-models/get", params={"name": name}, missing_ok=True) is None:
            return 1
        made = self._versions(f"name = '{name}'")
        return None if any(v["run_id"] == run_id for v in made) else 1 + max((int(v["version"]) for v in made), default=0)

    def register(self, name: str, info: dict, file: str, tags: Mapping[str, str]) -> int:
        """기록의 파일을 등록된 모델의 판으로. 같은 기록은 한 판뿐이라 끊긴 뒤 다시 불러도 그 판을 돌려줌."""
        if self.call("GET", "mlflow/registered-models/get", params={"name": name}, missing_ok=True) is None:
            self.call("POST", "mlflow/registered-models/create", json={"name": name})
        made = self._versions(f"name = '{name}' AND run_id = '{info['run_id']}'")
        if not made:
            made = [self.call("POST", "mlflow/model-versions/create", json={
                "name": name, "source": f"{info['artifact_uri']}/{file}", "run_id": info["run_id"], "tags": pairs(tags)})["model_version"]]
        version = max(int(v["version"]) for v in made)
        if version == max(int(v["version"]) for v in self._versions(f"name = '{name}'")):  # 옛 기록을 다시 등록해도 별명이 옛 판으로 가지 않게
            self.call("POST", "mlflow/registered-models/alias", json={"name": name, "alias": CHALLENGER, "version": str(version)})
        return version

    def _versions(self, query: str) -> list[dict]:
        found, token = [], None
        while True:
            page = self.call("GET", "mlflow/model-versions/search", params={"filter": query, **({"page_token": token} if token else {})})
            found += page.get("model_versions", [])
            if not (token := page.get("next_page_token")):
                return found


def connect(*, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    uri = os.environ.get("MLFLOW_TRACKING_URI", "").strip()
    if not uri:
        raise SystemExit("환경 변수 MLFLOW_TRACKING_URI 가 없습니다")
    try:
        return httpx.Client(base_url=uri, timeout=30, transport=transport)
    except httpx.InvalidURL:  # 오류 글에 비밀번호의 앞부분이 들 수 있음
        raise SystemExit("MLFLOW_TRACKING_URI 의 주소가 틀렸습니다") from None
