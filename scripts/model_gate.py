"""관문: 새 모델의 평가를 지금 것과 견주고, 통과하면 MLflow 에 등록하고 서비스 DB 의 표(`model_artifact`)에 넣습니다. 켜는 것은 관리자가 설정으로 합니다.

- 먼저 평가가 정말 이 모델 파일로 잰 것인지(SHA-256), 견주는 쪽이 지금 쓰는 것인지, 두 평가의 조건(코드 · 자료 · 문항 · 설정)이 같은지 봅니다.
- 늘 막음: 자리 표의 `zero`(권한 밖 문서 · 섞인 법령 · 지난 판 · 모델이 빠진 찾기)와 학습 자료의 A급. 값이 없어도 막습니다.
- 회사가 정함: 설정 `model_gate`.
- 통과하지 못하면 아무것도 등록하지 않고 끝 코드 1. 여러 번 불러도 한 판입니다.

평가 파일: `ranking` 은 eval_retrieval · eval_qa · eval_ragas 의 결과 셋(근거가 바뀌므로 답변까지 모두). 다른 자리는
  {"model_sha256": …, "scores": {자리 표의 이름: 값}} 한 파일이면 됩니다.

환경 변수: MLFLOW_TRACKING_URI, DATABASE_URL(rag_pipeline 계정. 표에 넣고 설정을 읽음)
사용: PYTHONPATH=apps:scripts python scripts/model_gate.py --slot ranking --run <학습 기록의 번호> --model <모델 파일> --data <설명서>
      --now <결과 JSON> … --candidate <결과 JSON> …
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import NamedTuple

import asyncpg
from eval_versions import file_sha256
from log_eval_to_mlflow import kind_of
from mlflow_rest import Server, connect

from rag_shared.models import inline
from rag_shared.models.slots import SLOTS, setting_key
from rag_shared.models.store import ServedModel
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.model_gate import ModelGate

SCORES = "scores"  # 자리마다의 평가가 낸 점수만 든 파일
RANKING_KINDS = frozenset({"retrieval", "qa", "ragas"})
# 두 평가에서 달라도 되는 칸. 나머지(코드 · 자료 · 문항 · 설정 · LLM)는 같아야 함
MAY_DIFFER = {"model_sha256", "started_at", "finished_at", "answers_sha", "stage1_sha", "concurrency"}
INSERT_SQL = """
INSERT INTO model_artifact (slot, version, kind, content, sha256, mlflow_run_id, gate, trained_with)
VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb) ON CONFLICT (slot, version) DO NOTHING
"""


class Side(NamedTuple):
    """한쪽의 평가: 종류 → 결과."""
    results: dict[str, dict]
    files: dict[str, str]  # 종류 → 파일의 해시

    def config(self, kind: str) -> dict:
        return self.results[kind].get("meta" if kind == "ragas" else "config") or {}

    def models(self) -> set:
        """이 평가들이 켠 모델의 해시. 채점은 채점한 답을 낸 모델."""
        return {(self.results[kind] if kind == SCORES else self.config(kind)).get("model_sha256") for kind in self.results}

    def judged(self, *, require_ragas: bool = False) -> bool:
        """채점이 이 답변 평가의 답을 채점한 것인지."""
        if "ragas" not in self.results:
            return not require_ragas
        answers = self.config("qa").get("answers_sha") if "qa" in self.results else None
        return answers is not None and answers == self.config("ragas").get("answers_sha")


def required_kinds(slot: str) -> frozenset[str]:
    """자리마다 받아야 하는 평가 종류. `ranking` 은 세 평가 모두, 다른 자리는 점수 요약 파일."""
    return RANKING_KINDS if slot == "ranking" else frozenset({SCORES})


class Check(NamedTuple):
    name: str
    ok: bool
    now: float | None = None
    candidate: float | None = None
    allowed: float | None = None


def read_side(paths: list[Path]) -> Side:
    results, files = {}, {}
    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        try:
            kind = SCORES if isinstance(payload, dict) and isinstance(payload.get(SCORES), dict) else kind_of(payload)
        except ValueError as e:
            raise SystemExit(f"{path}: {e}") from None
        if kind in results:
            raise SystemExit(f"{path}: 같은 종류의 평가가 둘입니다({kind})")
        results[kind], files[kind] = payload, file_sha256(path)
    return Side(results, files)


def _at(value, *path):
    """겹친 칸의 값. 없으면 None."""
    for name in path:
        value = value.get(name) if isinstance(value, dict) else None
    return value


def measured(side: Side) -> dict[str, dict]:
    """평가마다 몇 문항을 어느 문항집으로 쟀는지. 막지는 않고 승인하는 사람이 봄."""
    count = lambda kind, result: _at(result, "counts", "evaluated") if kind == "ragas" else len(result["questions"]) if "questions" in result else None
    return {kind: {"questions": count(kind, result), "golden_sha": side.config(kind).get("golden_sha")} for kind, result in side.results.items()}


def _total(*values):
    return None if None in values else sum(values)


def scores_of(side: Side, slot: str = "ranking") -> dict[str, float | None]:
    """자리 표의 이름 → 값. 재지 않은 것은 None."""
    if slot != "ranking" and set(side.results) == {SCORES}:
        return side.results[SCORES][SCORES]
    found, answered, judged = (side.results.get(kind, {}) for kind in ("retrieval", "qa", "ragas"))
    outdated = [q.get("non_current") for q in answered.get("questions", [])]
    none_there = _at(answered, "summary", "table", "insufficient_evidence") or {}
    complete = _at(judged, "counts", "failed") == 0  # 채점하지 못한 답이 있으면 평균을 믿지 않음
    return {
        "leaks": _total(_at(found, "summary", "leaks"), _at(answered, "summary", "must", "leaks")),
        "law_mixed": _total(_at(found, "summary", "law_mixed"), _at(answered, "summary", "must", "law_mixed")),
        "non_current": _total(_at(found, "summary", "non_current_chunks"), len(sum(filter(None, outdated), [])) if outdated else None),
        "model_not_used": _total(*(_at(result, "summary", "model", "not_used") for result in (found, answered))),
        "recall": _at(found, "summary", "served", "core", "recall5"),
        "answer_points": _at(judged, "overall", "answer_point_coverage") if complete else None,
        "faithfulness": _at(judged, "overall", "faithfulness") if complete else None,
        "not_refused": none_there["n"] - none_there["correct"] if none_there.get("n") else None,
        "compute_ms_p95": _at(found, "summary", "model", "compute_ms_p95"),
    }


def same_conditions(now: Side, candidate: Side, slot: str | None = None) -> bool:
    """같은 종류의 평가를 같은 코드 · 자료 · 문항 · 설정으로 쟀는지."""
    if now.results.keys() != candidate.results.keys():
        return False
    if slot is not None and set(now.results) != required_kinds(slot):
        return False
    fixed = lambda side, kind: {k: v for k, v in side.config(kind).items() if k not in MAY_DIFFER}
    asked = lambda side, kind: sorted(q["id"] for q in side.results[kind].get("questions", []))
    return all(fixed(now, kind) == fixed(candidate, kind) and asked(now, kind) == asked(candidate, kind) for kind in now.results)


def judge(slot: str, now: Side, candidate: Side, policy: ModelGate) -> list[Check]:
    """점수의 판정. 값이 하나라도 없으면 그 줄은 막음."""
    gate, before, after = SLOTS[slot].gate, scores_of(now, slot), scores_of(candidate, slot)
    checks = [Check(name, after.get(name) == 0, before.get(name), after.get(name), 0) for name in gate.zero]
    for name in gate.not_lower:
        allowed = getattr(policy.may_drop, name, 0.0)
        checks.append(_compared(name, before.get(name), after.get(name), allowed, lower_is_worse=True))
    for name in gate.not_higher:
        allowed = policy.not_refused_may_rise if name == "not_refused" else 0
        checks.append(_compared(name, before.get(name), after.get(name), allowed, lower_is_worse=False))
    if SLOTS[slot].kind == "inline":
        spent = after.get("compute_ms_p95")
        checks.append(Check("compute_ms_p95", spent is not None and spent <= policy.compute_ms_p95, None, spent, policy.compute_ms_p95))
    return checks


def _compared(name: str, now: float | None, candidate: float | None, allowed: float, *, lower_is_worse: bool) -> Check:
    if now is None or candidate is None:
        return Check(name, False, now, candidate, allowed)
    worse = now - candidate if lower_is_worse else candidate - now
    return Check(name, worse <= allowed + 1e-9, now, candidate, allowed)


def read_model(slot: str, path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    try:
        model = inline.parse(text) if SLOTS[slot].kind == "inline" else ServedModel.model_validate_json(text)
    except ValueError as e:
        raise SystemExit(f"{path}: 이 자리의 모델 파일이 아닙니다({type(e).__name__})") from None
    if SLOTS[slot].kind == "inline" and model.slot != slot:
        raise SystemExit(f"{path}: 다른 자리의 모델입니다({model.slot})")
    return text


async def _in_use(conn, slot: str) -> str | None:
    """지금 쓰는 모델의 해시. 쓰지 않으면 None(규칙)."""
    champion = (await read_policy(conn, setting_key(slot))).champion
    return champion and champion.sha256


async def _numbers_go_on(conn, server: Server, slot: str, name: str, run_id: str) -> None:
    """MLflow 를 새로 세우면 번호가 1부터라 DB 의 판과 겹침. 등록한 뒤에 알면 쓰지 못할 판이 MLflow 에 남으므로 먼저 봄."""
    coming, newest = server.next_version(name, run_id), await conn.fetchval("SELECT max(version) FROM model_artifact WHERE slot = $1", slot) or 0
    if coming is not None and coming <= newest:
        raise SystemExit(f"DB 에는 {slot} 의 판 {newest} 까지 있는데 MLflow 가 다음에 줄 번호는 {coming} 입니다. 아무것도 등록하지 않았습니다."
                         f" MLflow 의 DB 를 백업에서 되살리거나, {name} 에 판을 {newest} 까지 만든 뒤 다시 부르세요")


async def pass_gate(conn, server: Server, args: argparse.Namespace) -> dict:
    """판정하고, 통과하면 등록까지. 돌려주는 것은 화면과 표에 남기는 결과."""
    text, sha, manifest = read_model(args.slot, args.model), file_sha256(args.model), json.loads(args.data.read_text(encoding="utf-8"))
    now, candidate, policy = read_side(args.now), read_side(args.candidate), await read_policy(conn, "model_gate")
    run = server.run_info(args.run)
    want, need_ragas = required_kinds(args.slot), args.slot == "ranking"
    checks = [
        Check("run_is_this_model", run["tags"].get("model_sha256") == sha and run["tags"].get("data_sha256") == manifest.get("sha256")),
        Check("required_evaluations", set(now.results) == want and set(candidate.results) == want),
        Check("measured_this_model", candidate.models() == {sha}),
        Check("compared_with_the_one_in_use", now.models() == {await _in_use(conn, args.slot)}),
        Check("same_conditions", same_conditions(now, candidate, args.slot)),
        Check("judged_these_answers", now.judged(require_ragas=need_ragas) and candidate.judged(require_ragas=need_ragas)),
        Check("grade_a_in_training", manifest.get("grade_a") == 0, None, manifest.get("grade_a"), 0),
        *judge(args.slot, now, candidate, policy),
    ]
    result = {"passed": all(check.ok for check in checks), "checks": [check._asdict() for check in checks],
              "evaluations": {"now": now.files, "candidate": candidate.files},
              "measured": {"now": measured(now), "candidate": measured(candidate)}, "policy": policy.model_dump(mode="json")}
    if not result["passed"]:
        return result
    tags = {k: v for k, v in run["tags"].items() if k.startswith("version_") or k in ("slot", "model_sha256", "data_sha256")}
    name = f"rag_{args.slot}"
    await _numbers_go_on(conn, server, args.slot, name, args.run)
    version = server.register(name, run, "model.json", tags | {"gate": "passed"})
    trained_with = {"data_sha256": manifest["sha256"], "versions": manifest["versions"], "trained_with": manifest["trained_with"]}
    await conn.execute(INSERT_SQL, args.slot, version, SLOTS[args.slot].kind, text, sha, args.run, json.dumps(result), json.dumps(trained_with, ensure_ascii=False))
    stored = await conn.fetchval("SELECT sha256 FROM model_artifact WHERE slot = $1 AND version = $2", args.slot, version)
    if stored != sha:
        raise SystemExit(f"model_artifact 에 판 {version} 이 이미 다른 모델로 있습니다")
    return result | {"version": version, "sha256": sha}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="새 모델의 관문과 등록")
    parser.add_argument("--slot", required=True, choices=sorted(SLOTS))
    parser.add_argument("--run", required=True, help="train_model.py 가 알려 준 run_id")
    parser.add_argument("--model", required=True, type=Path, help="등록할 모델 파일")
    parser.add_argument("--data", required=True, type=Path, help="배운 자료의 설명서")
    parser.add_argument("--now", required=True, nargs="+", type=Path, help="지금 쓰는 것(모델이나 규칙)의 평가")
    parser.add_argument("--candidate", required=True, nargs="+", type=Path, help="--model 로 켜고 잰 평가")
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None, *, transport=None) -> int:
    args = parse_args(argv)
    with connect(transport=transport) as client:
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            result = await pass_gate(conn, Server(client), args)
        finally:
            await conn.close()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
