"""모델의 길을 시험하는 재료: 작은 학습 자료, 평가 결과 셋. 단위 · 통합 시험이 같이 씀."""
import copy
import hashlib
import json

from trial_model import trained

import model_gate
import train_model

ROWS = [{"answer": a, "group": a // 2, "label": "sufficient", "useful": c == 2, "rrf": 0.03 - c / 100, "cosine": 0.2 + c / 10, "keyword_rank": c + 1, "vector_rank": None}
        for a in range(20) for c in range(3)]  # 답은 늘 RRF 가 가장 낮은 조각에


def data(folder, rows=ROWS, **changes):
    file = folder / "rows.jsonl"
    file.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    manifest = {"slot": "ranking", "file": file.name, "sha256": hashlib.sha256(file.read_bytes()).hexdigest(), "grade_a": 0, "rows": len(rows),
                "trained_with": trained("m"), "versions": {"code": "c0de", "embedding": "m"}} | changes
    path = folder / "manifest.json"
    path.write_text(json.dumps({k: v for k, v in manifest.items() if v is not ...}, ensure_ascii=False), encoding="utf-8")
    return path


def train(server, path, out, trainer="trial_trainer:by_weight"):
    return train_model.main(["--trainer", trainer, "--data", str(path), "--out", str(out)], transport=server)


RETRIEVAL = {"config": {"model_sha256": None, "code_sha": "c", "golden_sha": "g", "started_at": "t"}, "questions": [{"id": "Q1"}],
             "summary": {"hybrid": {}, "leaks": 0, "law_mixed": 0, "non_current_chunks": 0, "served": {"core": {"recall5": 0.95}}}}
QA = {"config": {"model_sha256": None, "answers_sha": "a1", "code_sha": "c"}, "questions": [{"id": "Q1", "non_current": []}],
      "summary": {"must": {"leaks": 0, "law_mixed": 0}, "table": {"insufficient_evidence": {"n": 25, "correct": 23}}}}
RAGAS = {"meta": {"model_sha256": None, "answers_sha": "a1", "judge_model": "j"}, "counts": {"failed": 0, "evaluated": 1}, "overall": {"answer_point_coverage": 0.9, "faithfulness": 0.8}}
USED = {"not_used": 0, "compute_ms_p95": 0.5}


def changed(raw, path, value):
    raw = copy.deepcopy(raw)
    node = raw
    *head, last = path.split(".")
    for name in head:
        node = node[name]
    if value is ...:
        del node[last]
    else:
        node[last] = value
    return raw


def side(tmp_path, name, **changes):
    """평가 셋. `changes` 는 `종류__칸.칸` → 값(`...` 은 뺌)."""
    results = {"retrieval": RETRIEVAL, "qa": QA, "ragas": RAGAS}
    if name == "candidate":
        for kind in ("retrieval", "qa"):
            results[kind] = changed(changed(results[kind], "summary.model", USED), "config.model_sha256", "sha")
        results["ragas"] = changed(RAGAS, "meta.model_sha256", "sha")
    for key, value in changes.items():
        kind, path = key.split("__")
        results[kind] = changed(results[kind], path, value)
    paths = []
    for kind, payload in results.items():
        paths.append(tmp_path / f"{name}.{kind}.json")
        paths[-1].write_text(json.dumps(payload))
    return model_gate.read_side(paths)
