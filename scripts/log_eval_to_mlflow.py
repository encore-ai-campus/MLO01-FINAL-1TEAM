"""평가 결과 JSON(eval_retrieval · eval_qa · eval_ragas)을 MLflow 에 올립니다. 지난 결과도 같은 명령입니다.

- 설정은 parameter, 점수는 metric, 판과 해시는 tag. 이름은 W3-R1-02B 3.1 을 따르고, 결과에 없는 것은 `unknown`.
- 결과 파일의 해시로 찾으므로 끝까지 올라간 것은 두 번 올려도 한 번입니다.
- 올리다 끊긴 것은 다시 부르면 새 기록으로 올립니다. 끊긴 기록은 다른 사람이 올리는 중인 것과 가를 수 없어 지우지 않고 번호를 알립니다.
- 글자 값은 `TEXT_FIELDS` 에 적어 둔 칸만 보냅니다. 설정에 다른 글자 칸이 있으면 빼고 이름을 알리고, 점수나 문항에 있으면 파일을 거절합니다.
  접속 주소 · 계정 · 키의 칸은 숫자여도 뺍니다. 숫자와 참거짓은 목록 없이 보내므로 점수가 늘어도 고칠 것이 없습니다.
- 여러 파일 가운데 하나라도 거절되면 아무것도 보내지 않습니다. 작업 폴더의 파일(JSONL)은 받지 않습니다.
- MLflow 패키지 없이 공식 REST API 를 부릅니다. 파일을 두는 자리는 서버가 정합니다(`--artifacts-destination`).

환경 변수: MLFLOW_TRACKING_URI(예: http://127.0.0.1:5000)
사용: python scripts/log_eval_to_mlflow.py <결과 JSON> [<결과 JSON> ...]
      같은 결과는 한 번에 한 사람만 올립니다. 동시에 올리면 기록이 둘 생길 수 있습니다.
기록을 볼 때: 청크 번호는 청킹을 바꾸면 다른 글을 가리킵니다. 코드나 자료의 해시(`code_sha` · `shared_code_sha` · `data_sha`)가 다른 기록끼리는
      번호를 견주지 않습니다. 질문과 답변의 글은 평가를 돌린 자리의 작업 폴더에서 봅니다(`run.json` 의 `started_at` 이 태그와 같은 폴더).
"""
import argparse
import hashlib
import json
import math
import os
import re
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import httpx
from eval_ragas import KST, REFERENCE_NOTE

UNKNOWN = "unknown"
CODE = re.compile(r"[\w.:<>/()+\-=|,]{0,200}", re.ASCII)  # 문항 번호 · 문서 번호 · 해시 · 시각 · 모델 이름. 띄어 쓴 글과 한글은 걸림
# 아래 두 이름은 `snake` 로 꼴을 맞춘 뒤 견줌
TEXT_KEYS = {"query", "question", "answer", "answer_text", "contexts", "reference", "expected_answer_points", "text"}
# 접속 자리 · 계정 · 키가 드는 칸. 앞쪽은 이름 어디에 있어도, 뒤쪽은 끝에 올 때만(`embed_max_tokens`, 문항의 `key` 는 남김)
ADDRESS_KEY = re.compile(r"(.*_)?(host|hostname|server|endpoint|uri|dsn|addr|address|account|user|username|password|secret)(_.*)?"
                         r"|(.*_)?(origin|target|url|file|path|token)|.+_key")
# 이름이 평범한 칸에 든 주소와 키: `://` · IP · 호스트:포트 · sk-…
ADDRESS = re.compile(r"://|(?<![\w.])(\d{1,3}\.){3}\d{1,3}(?![\w.])|[\w.-]*[A-Za-z][\w.-]*:\d{2,5}(?![\w:])|\bsk-\w", re.ASCII)
# 3.1 의 설정 이름. 결과에 없으면 unknown 으로 적어 빠진 것이 보이게 함
SEARCH_PARAMS = ("channel_mode", "rrf_k", "hnsw_iterative_scan", "hnsw_max_scan_tuples", "dict_version", "expansion_limit",
                 "include_benchmark", "embed_model_rev")
RENAMED = {"ontology_expansion_limit": "expansion_limit", "expansion": "ontology_expansion_enabled"}
SEARCH_TAGS = ("code_sha", "shared_code_sha", "rules_sha", "golden_sha", "data_sha", "dict_version", "embed_model_rev",
               "embed_tokenizer_sha256", "started_at", "finished_at")
TAGS = {
    "retrieval": SEARCH_TAGS,
    "qa": (*SEARCH_TAGS, "prompt_sha", "schema_sha", "stage1_sha", "answers_sha", "transfer_policy_sha256",
           "generation_destination_sha"),
    "ragas": ("code_sha", "golden_sha", "answers_sha", "started_at", "finished_at"),
}
# 글자 값을 보내는 칸의 자리(설정에는 위의 태그도). `[]` 는 목록의 안, `*` 는 이름 하나. 평가 스크립트에 글자 칸을 더하면 여기에도 적음
TEXT_FIELDS = {
    "retrieval": """
        config.answer_evidence.checks[].piece config.answer_texts_sha config.embed_model config.graph_backend config.hnsw_max_scan_tuples config.ontology_expansion_mode
        config.r3_mode config.settings_from
        summary.today summary.unreachable[] summary.reachable_misses[] summary.acl_003.top_docs[] summary.acl_003.discoverable_hints[]
        summary.r3.missed[] summary.r3.wrong[] summary.r3.insufficient_evidence.missed[]
        summary.r3.acl_block.missed[] summary.r3.wrongly_blocked[]
        questions[].id questions[].category questions[].mode questions[].actor questions[].pack questions[].expected[]
        questions[].top_docs[] questions[].graph_top_docs[] questions[].discoverable_hints[]""",
    "qa": """
        config.answer_evidence.checks[].piece config.answer_texts_sha config.settings_from config.today config.age_graph_name config.documents_sha config.egress_approval_revision config.embed_model config.generation_api
        config.graph_backend config.llm_model config.llm_options_profile config.llm_provider config.llm_reasoning_effort config.llm_thinking
        config.ontology_expansion_mode config.qa_rewrite_mode config.r3_mode config.request_options.reasoning_effort
        config.request_options.thinking.type config.stage1_ref config.transfer_policy_status config.verify_long_interval_chapters
        summary.must.r3_diff_from_stage1[] summary.case_status_blocked[] summary.fallback_codes[] summary.provider_validation.reason
        summary.no_answer_sentences.questions[].id summary.overlap.low[].id
        questions[].key questions[].kind questions[].id questions[].previous questions[].behavior questions[].result questions[].notices[]
        questions[].top5[][] questions[].sent[] questions[].evidence_docs[] questions[].evidence_chunks[] questions[].excerpt_docs[]
        questions[].cards[][] questions[].discoverable_docs[] questions[].hidden_cited[] questions[].leaks[] questions[].non_current[]
        questions[].r1_dropped_expected[] questions[].llm.citations[][] questions[].llm.error questions[].llm.reason""",
    "ragas": """
        meta.embed_model meta.judge_model meta.judge_provider meta.judge_thinking meta.metrics[] meta.reference_basis meta.reference_note
        grade_a_or_unknown_excluded_ids[] low_scoring.*[].id low_scoring.*[].behavior
        items[].key items[].id items[].behavior items[].error""",
}
SETTINGS = {"retrieval": "config", "qa": "config", "ragas": "meta"}
NAME = re.compile(r"\w[\w.\- :]{0,249}", re.ASCII)  # MLflow 가 받는 이름. `/` 는 경로 꼴이면 거절해서 쓰지 않음
BATCH = {"params": 100, "tags": 100, "metrics": 1000}  # runs/log-batch 한 번의 상한(MLflow REST API 문서)


class Refused(ValueError):
    """보내지 않는 까닭. 우리가 쓴 글이라 화면에 그대로 적음(값과 파일 이름은 넣지 않음)."""


class Result(NamedTuple):
    kind: str
    name: str
    sha: str
    start_ms: int
    end_ms: int
    params: dict[str, str]
    metrics: dict[str, float]
    tags: dict[str, str]
    document: dict  # 보낼 칸만 남긴 결과. 파일로 함께 남김
    left_out: list[str]  # 설정에서 뺀 글자 칸의 이름


def snake(name: str) -> str:
    """`apiKey` · `API-Key` → `api_key`"""
    return re.sub(r"[\W_]+", "_", re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name)).lower()


def is_text(value: str) -> bool:
    return bool(ADDRESS.search(value)) or not CODE.fullmatch(value)


def spot(where: tuple[str, ...]) -> str:
    return ".".join(where).replace(".[]", "[]") or "맨 위"


class Screen:
    """결과에서 보낼 칸만 남김. 자리는 이름의 묶음으로 견줌: 점이 든 이름이 다른 칸인 척하지 못함."""

    def __init__(self, kind: str):
        self.section, self.left_out = SETTINGS[kind], []
        fields = [*TEXT_FIELDS[kind].split(), *(f"{self.section}.{tag}" for tag in TAGS[kind])]
        self.fields = [tuple(field.replace("[]", ".[]").split(".")) for field in fields]

    def listed(self, where: tuple[str, ...]) -> bool:
        return any(len(field) == len(where) and all(a in ("*", b) for a, b in zip(field, where)) for field in self.fields)

    def has_unlisted_text(self, value, where: tuple[str, ...]) -> bool:
        if isinstance(value, dict):
            return any(self.has_unlisted_text(v, (*where, k)) for k, v in value.items())
        if isinstance(value, list):
            return any(self.has_unlisted_text(v, (*where, "[]")) for v in value)
        return isinstance(value, str) and not self.listed(where)

    def keep(self, value, where: tuple[str, ...] = ()):
        """보내면 안 되는 것이 있으면 멈춤. 오류에는 자리만 적고 값은 적지 않음."""
        if isinstance(value, dict):
            return {key: self.keep(item, (*where, key)) for key, item in value.items() if self.wanted(key, item, where)}
        if isinstance(value, list):
            return [self.keep(item, (*where, "[]")) for item in value]
        if isinstance(value, str) and (not self.listed(where) or (is_text(value) and value != REFERENCE_NOTE)):
            raise Refused(f"글이나 주소가 들 수 있는 칸이 있습니다({spot(where)})")
        return value

    def wanted(self, key: str, item, where: tuple[str, ...]) -> bool:
        if ADDRESS_KEY.fullmatch(snake(key)):
            return False
        if is_text(key):
            raise Refused(f"글이나 주소로 보이는 칸 이름이 있습니다({spot(where)})")
        at = (*where, key)
        if snake(key) in TEXT_KEYS:
            raise Refused(f"글이 드는 칸이 있습니다({spot(at)})")
        if at[0] == self.section and not isinstance(item, dict) and self.has_unlisted_text(item, at):
            self.left_out.append(spot(at))
            return False
        return True


def flat(value, prefix: str = "") -> Iterator[tuple[str, object]]:
    """겹친 설정 · 점수를 `a.b.c` 이름으로 폄. 목록과 빈 값은 그대로 냄."""
    if not isinstance(value, dict):
        yield prefix, value
        return
    for key, item in value.items():
        yield from flat(item, f"{prefix}.{key}" if prefix else key)


def named(pairs: Iterable[tuple[str, object]]) -> dict:
    """서버가 거절할 이름과 겹쳐서 하나가 사라질 이름을 보내기 전에 거름."""
    out = {}
    for name, value in pairs:
        if not NAME.fullmatch(name) or name in out:
            raise Refused(f"{'겹치는' if name in out else 'MLflow 가 받지 않는'} 이름이 있습니다({name[:80]})")
        out[name] = value
    return out


def numbers(*values: dict) -> dict[str, float]:
    """숫자 · 참거짓인 점수만. 이름에 못 쓰는 글자는 `_` 로."""
    out = named((re.sub(r"[^\w.\- ]", "_", k), float(v)) for value in values for k, v in flat(value) if isinstance(v, (int, float)))
    if not all(map(math.isfinite, out.values())):
        raise Refused("너무 큰 숫자가 있습니다")
    return out


def kind_of(payload) -> str:
    if isinstance(payload, dict):
        if isinstance(payload.get("overall"), dict) and isinstance(payload.get("meta"), dict):
            return "ragas"
        summary = payload.get("summary")
        if isinstance(summary, dict) and isinstance(payload.get("questions"), list):
            if "hybrid" in summary:
                return "retrieval"
            if "must" in summary:
                return "qa"
    raise Refused("eval_retrieval · eval_qa · eval_ragas 의 결과가 아닙니다")


def official_metrics(kind: str, payload: dict) -> dict[str, float | None]:
    """3.1 의 점수 이름으로 한 번 더 적음. 재지 않는 것(법령 누출 · 원점수 노출)은 적지 않음."""
    if kind == "ragas":
        return {}
    summary = payload["summary"]
    if kind == "qa":
        negative = summary.get("table", {}).get("insufficient_evidence", {"n": 0})
        # 대체 응답도 분모에 듦. abstention.recall 은 빼고 나눠 LLM 이 실패할수록 올라감
        return {"acl_violation_count": summary["must"]["leaks"],
                "negative_reject_rate": negative["correct"] / negative["n"] if negative["n"] else None,
                "negative_question_count": negative["n"]}
    negative = [q["graph_insufficient"] if q.get("procedure") else q["insufficient"] for q in payload["questions"] if q["category"] == "insufficient_evidence"]
    # 앞서 잰 결과에는 서버가 고르는 길(`served`)과 핵심 · 벤치마크의 나눔이 없음
    split = summary.get("served") or {"core": {"n": summary["reachable"]} | summary["hybrid"]["reachable"], "benchmark": {"recall5": None}}
    return {
        "core_recall_at_5": split["core"]["recall5"],
        "core_question_count": split["core"]["n"],  # 핵심 가운데 정답이 있고 질문자가 모두 볼 수 있는 문항
        "benchmark_split_recall_at_5": split["benchmark"]["recall5"],
        "acl_violation_count": summary["leaks"],
        "negative_reject_rate": sum(negative) / len(negative) if negative else None,
        "negative_question_count": len(negative),
        "search_latency_p50_ms": summary["latency_ms"]["p50"],
        "search_latency_p95_ms": summary["latency_ms"]["p95"],
    }


def scores(kind: str, payload: dict) -> dict[str, float]:
    if kind == "ragas":
        rest = {k: payload.get(k, {}) for k in ("counts", "valid_counts", "by_behavior")}
        return numbers(payload["overall"], rest)
    return numbers(payload["summary"], official_metrics(kind, payload))


def settings(kind: str, config: dict, name: str) -> tuple[dict[str, str], dict[str, str]]:
    """설정을 (parameter, tag) 로 나눔."""
    known = named((RENAMED.get(k, k), ",".join(map(str, v)) if isinstance(v, list) else str(v))
                  for k, v in flat(config) if v not in (None, "", []))
    if kind != "ragas":
        if "vector_channel_enabled" in known:
            known["channel_mode"] = "hybrid" if known["vector_channel_enabled"] == "True" else "bm25"
        known = dict.fromkeys(SEARCH_PARAMS, UNKNOWN) | known
    tags = {k: known.get(k, UNKNOWN) for k in TAGS[kind]}
    params = {k: v for k, v in known.items() if k not in tags or k in SEARCH_PARAMS}
    return {"exp_id": name} | params, tags


def to_ms(at: str) -> int:
    when = datetime.fromisoformat(at)
    return int((when if when.tzinfo else when.replace(tzinfo=KST)).timestamp() * 1000)


def read_result(path: Path) -> Result:
    raw = path.read_bytes()

    def not_a_number(token):
        raise Refused(f"숫자가 아닌 값({token})이 있습니다")

    payload = json.loads(raw, parse_constant=not_a_number)
    kind = kind_of(payload)
    screen = Screen(kind)
    document = screen.keep(payload)
    if is_text(path.stem):
        raise Refused("파일 이름이 글이나 주소로 보입니다")
    params, tags = settings(kind, document.get(screen.section) or {}, path.stem)
    sha = hashlib.sha256(raw).hexdigest()
    ran_at = next((t for t in (tags["started_at"], payload.get("summary", {}).get("today")) if t and t != UNKNOWN), None)
    start = to_ms(ran_at) if ran_at else int(path.stat().st_mtime * 1000)
    end = to_ms(tags["finished_at"]) if tags["finished_at"] != UNKNOWN else start
    return Result(kind, path.stem, sha, start, end, params, scores(kind, document),
                  tags | {"eval_kind": kind, "result_sha256": sha}, document, screen.left_out)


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

    def upload(self, result: Result) -> tuple[str, str]:
        """run 의 번호와 한 일. 이미 끝까지 올라간 것은 건드리지 않음."""
        experiment = self.experiment(f"rag_eval_{result.kind}")
        # shortcut: 같은 파일을 동시에 두 곳에서 올리면 끝난 기록이 둘 남을 수 있음, 여러 사람이 자동으로 올리게 되면 서버 쪽 잠금으로
        found = [run["info"] for run in self.call("POST", "mlflow/runs/search", json={
            "experiment_ids": [experiment], "filter": f"tags.result_sha256 = '{result.sha}'"}).get("runs", [])]
        unfinished = [info["run_id"] for info in found if info["status"] != "FINISHED"]
        if unfinished:  # 올린 설정은 바꿀 수 없어 이어 쓰지 않음
            print(f"{result.name}: 끝나지 않은 기록이 있습니다({', '.join(unfinished)}). 올리는 중인 것이 아니면 MLflow 에서 지우세요", flush=True)
        for info in found:
            if info["status"] == "FINISHED":
                return info["run_id"], "이미 있음"
        info = self.call("POST", "mlflow/runs/create", json={
            "experiment_id": experiment, "run_name": result.name, "start_time": result.start_ms,
            "tags": [{"key": "result_sha256", "value": result.sha}]})["run"]["info"]
        self.log(info, result)
        return info["run_id"], "올림"

    def log(self, info: dict, result: Result) -> None:
        folder = info["artifact_uri"].removeprefix("mlflow-artifacts:/")
        if folder.startswith("/") or folder == info["artifact_uri"]:
            raise SystemExit("MLflow 서버가 파일을 대신 받는 방식(--artifacts-destination)이 아닙니다. 서버의 저장 자리를 확인하세요")
        items = {
            "params": [{"key": k, "value": v} for k, v in result.params.items()],
            "tags": [{"key": k, "value": v} for k, v in result.tags.items()],
            "metrics": [{"key": k, "value": v, "timestamp": result.start_ms, "step": 0} for k, v in result.metrics.items()],
        }
        for field, rows in items.items():
            for i in range(0, len(rows), BATCH[field]):
                self.call("POST", "mlflow/runs/log-batch", json={"run_id": info["run_id"], field: rows[i:i + BATCH[field]]})
        self.call("PUT", f"mlflow-artifacts/artifacts/{folder}/result.json",
                  content=json.dumps(result.document, ensure_ascii=False, indent=1).encode())
        self.call("POST", "mlflow/runs/update", json={"run_id": info["run_id"], "status": "FINISHED", "end_time": result.end_ms})


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> None:
    parser = argparse.ArgumentParser(description="평가 결과 JSON 을 MLflow 에 올림")
    parser.add_argument("results", nargs="+", type=Path, help="eval_retrieval · eval_qa · eval_ragas 의 결과 JSON")
    paths = parser.parse_args(argv).results
    uri = os.environ.get("MLFLOW_TRACKING_URI", "").strip()
    if not uri:
        raise SystemExit("환경 변수 MLFLOW_TRACKING_URI 가 없습니다")
    results = []
    for nth, path in enumerate(paths, 1):  # 모두 읽어 본 뒤에 올림: 하나라도 틀리면 아무것도 보내지 않음
        try:
            results.append(read_result(path))
        except Refused as e:
            raise SystemExit(f"{nth}번째 파일: {e}") from None
        except Exception as e:  # 라이브러리의 오류 글에는 값이나 경로가 들 수 있어 종류만 적음
            raise SystemExit(f"{nth}번째 파일을 읽지 못했습니다({type(e).__name__})") from None
    for nth, result in enumerate(results, 1):
        if result.left_out:
            print(f"{nth}번째 파일: 적어 두지 않은 글자 칸을 설정에서 뺐습니다({', '.join(result.left_out)})", flush=True)
    try:
        client = httpx.Client(base_url=uri, timeout=30, transport=transport)
    except httpx.InvalidURL:  # 오류 글에 비밀번호의 앞부분이 들 수 있음
        raise SystemExit("MLFLOW_TRACKING_URI 의 주소가 틀렸습니다") from None
    with client:
        server = Server(client)
        for result in results:
            run_id, done = server.upload(result)
            print(f"rag_eval_{result.kind} {result.name} {run_id} {done}", flush=True)


if __name__ == "__main__":
    main()
