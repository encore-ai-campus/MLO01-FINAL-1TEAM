"""모델 하나를 배우게 하고 MLflow 에 적습니다. 자료를 나누고 재는 일은 이 명령이 맡아, 학습 함수는 재는 묶음을 미리 보지 못합니다.

아무 코드나 돌리는 명령이라 서버 이미지에 넣지 않습니다. scikit-learn 같은 학습 라이브러리는 부르는 환경의 것을 씁니다.

- 자료: 설명서(`manifest.json`)와 그 옆의 자료 파일. `rag_pipeline` 의 `build_training_data` 가 만든 것이 아니어도 아래 칸이 있으면 받습니다.
    slot(자리) · file(자료 파일 이름) · sha256(그 파일의 해시) · grade_a(A급이 든 줄 수. 0 이어야 함) · trained_with(배운 때의 값의 해시) · versions(판 여섯)
  자료 파일은 줄마다 `group`(비슷한 질문의 묶음 번호)이 있는 JSONL 이나 Parquet 입니다.
- `useful`(그 조각에 답이 있었는지)이 빈 줄은 판정하지 않은 것입니다. 이 명령은 그대로 넘기므로, 조각의 맞고 틀림을 배우는 함수는 `judged(rows)` 로 빼고 씁니다.
  답변의 표시(`label`)만 배우는 함수는 모든 줄을 씁니다.
- 나누기: 묶음 번호로 셋(배우는 60% · 고르는 20% · 재는 20%). 같은 묶음은 한쪽에만 듭니다.
- 학습 함수 `trainer(learn, choose) -> Trained`: 줄의 목록 둘을 받아 모델(이 저장소의 JSON 모양, 배운 때의 값은 이 명령이 넣음), 설정, 점수를 내는 함수를 돌려줍니다.
  기준값을 고르는 일은 `choose` 로 하고, 재는 묶음의 점수는 이 명령이 끝에 한 번만 냅니다.

환경 변수: MLFLOW_TRACKING_URI
사용: PYTHONPATH=apps:scripts python scripts/train_model.py --trainer <모듈:함수> --data <설명서> --out <모델 파일>
"""
import argparse
import hashlib
import importlib
import json
import random
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from eval_versions import REPO, file_sha256, sha256
from log_eval_to_mlflow import ADDRESS_KEY, REFERENCE_NOTE, TEXT_KEYS, Refused, is_text, numbers, snake
from mlflow_rest import Run, Server, connect

from rag_shared.current_version import KST
from rag_shared.models import inline
from rag_shared.models.slots import SLOTS
from rag_shared.models.store import ServedModel

VERSIONS = ("code", "prompt", "dictionary", "embedding", "data", "policy")  # 답변 기록의 판 여섯
MODEL_FILE, MANIFEST_FILE = "model.json", "manifest.json"
Rows = list[dict]


class Trained(NamedTuple):
    model: dict  # `inline.InlineModel` 이나 `store.ServedModel` 의 모양
    params: dict[str, object]
    score: Callable[[Rows], dict[str, float]]  # 처음 보는 줄에서의 점수


class Data(NamedTuple):
    manifest: dict
    rows: Rows
    sha256: str


def refuse_text(value, where: str = "") -> None:
    """글이나 주소 · 비밀 키가 들 수 있는 칸이나 값이 있으면 멈춤. 오류에는 자리만 적고 값은 적지 않음."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or snake(key) in TEXT_KEYS or ADDRESS_KEY.fullmatch(snake(key)) or is_text(key):
                raise Refused(f"글이나 주소가 들 수 있는 칸이 있습니다({where or '맨 위'})")
            refuse_text(item, f"{where}.{key}")
    elif isinstance(value, list):
        for item in value:
            refuse_text(item, f"{where}[]")
    elif isinstance(value, str) and value != REFERENCE_NOTE and is_text(value):
        raise Refused(f"글이나 주소로 보이는 값이 있습니다({where})")


def read_data(path: Path) -> Data:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    missing = sorted({"slot", "file", "sha256", "grade_a", "trained_with", "versions"} - manifest.keys())
    if missing:
        raise SystemExit(f"{path}: 설명서에 없는 칸 {missing}")
    if manifest["slot"] not in SLOTS:
        raise SystemExit(f"{path}: 없는 자리입니다")
    if manifest["grade_a"] != 0:
        raise SystemExit(f"{path}: A급이 든 자료이거나 세지 않은 자료입니다")
    file = path.with_name(Path(manifest["file"]).name)
    if file_sha256(file) != manifest["sha256"]:
        raise SystemExit(f"{file}: 설명서의 해시와 다릅니다")
    try:
        refuse_text({k: v for k, v in manifest.items() if k != "file"})
        refuse_text(manifest["file"], ".file")
    except ValueError as e:
        raise SystemExit(str(e)) from None
    rows = _rows(file)
    if any(not isinstance(row.get("group"), int) for row in rows):
        raise SystemExit(f"{file}: 묶음 번호(group)가 없는 줄이 있습니다")
    return Data(manifest, rows, manifest["sha256"])


def _rows(file: Path) -> Rows:
    if file.suffix == ".parquet":
        from rag_pipeline.parquet_file import read_rows  # pyarrow 는 이 형식일 때만
        return [row for batch in read_rows(file) for row in batch]
    return [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]


def judged(rows: Rows) -> Rows:
    """검수자가 맞는지 틀린지 말한 줄만. 빈 `useful` 은 고르지 않았다는 뜻일 뿐 "아님"이 아니므로 조각의 맞고 틀림은 이 줄로만 배우고 잼."""
    return [row for row in rows if row.get("useful") is not None]


def split(rows: Rows, seed: int) -> tuple[Rows, Rows, Rows]:
    """묶음마다 한쪽에만."""
    groups = sorted({row["group"] for row in rows})
    if len(groups) < 5:
        raise SystemExit(f"묶음이 {len(groups)}개뿐이라 나눌 수 없습니다(다섯은 있어야 함)")
    random.Random(seed).shuffle(groups)
    held = max(1, len(groups) // 5)
    side = {g: 2 if i < held else 1 if i < 2 * held else 0 for i, g in enumerate(groups)}
    parts: tuple[Rows, Rows, Rows] = ([], [], [])
    for row in rows:
        parts[side[row["group"]]].append(row)
    return parts


def model_text(slot: str, trained: Trained, trained_with: dict) -> str:
    """자리에 맞는 모양인지 본 모델 파일의 글."""
    if SLOTS[slot].kind == "served":
        return ServedModel.model_validate(trained.model).model_dump_json()
    text = json.dumps(trained.model | {"slot": slot, "trained_with": trained_with}, ensure_ascii=False, sort_keys=True)
    inline.parse(text)
    return text


def trainer_of(name: str) -> Callable[[Rows, Rows], Trained]:
    if not re.fullmatch(r"[\w.]+:\w+", name, re.ASCII):
        raise SystemExit("--trainer 는 <모듈>:<함수> 입니다")
    module, function = name.split(":")
    return getattr(importlib.import_module(module), function)


def as_run(name: str, data: Data, trained: Trained, text: str, seed: int, parts: tuple[Rows, Rows, Rows], started: datetime) -> Run:
    learn, choose, held = parts
    model_sha = hashlib.sha256(text.encode()).hexdigest()
    params = {"trainer": name, "seed": str(seed), "rows_learn": str(len(learn)), "rows_choose": str(len(choose)), "rows_measure": str(len(held)),
              **{f"trainer.{k}": str(v) for k, v in trained.params.items()}}
    tags = {"slot": data.manifest["slot"], "data_sha256": data.sha256, "model_sha256": model_sha,
            "code_sha": sha256(REPO / "scripts/train_model.py", *sorted((REPO / "apps/rag_shared").rglob("*.py"))),
            **{f"version_{v}": str(data.manifest["versions"].get(v) or "unknown") for v in VERSIONS}}
    metrics = numbers({"measure": trained.score(held)})
    refuse_text({"params": params, "tags": tags, "metrics": metrics})
    files = {MODEL_FILE: text.encode(), MANIFEST_FILE: json.dumps(data.manifest, ensure_ascii=False, indent=1).encode()}
    ms = lambda at: int(at.timestamp() * 1000)
    return Run(f"rag_train_{data.manifest['slot']}", name.rpartition(":")[2], ("train_key", f"{data.sha256}-{model_sha}"), ms(started), ms(datetime.now(KST)), params, metrics, tags, files)


def main(argv: list[str] | None = None, *, transport=None) -> str:
    parser = argparse.ArgumentParser(description="모델을 배우게 하고 MLflow 에 적음")
    parser.add_argument("--trainer", required=True, help="학습 함수 <모듈>:<함수>")
    parser.add_argument("--data", required=True, type=Path, help="자료의 설명서(manifest.json)")
    parser.add_argument("--out", required=True, type=Path, help="모델 파일을 쓸 자리. 평가의 --model 과 관문이 읽음")
    parser.add_argument("--seed", type=int, default=0, help="묶음을 나누는 씨앗")
    args = parser.parse_args(argv)
    client = connect(transport=transport)
    started, data = datetime.now(KST), read_data(args.data)
    parts = split(data.rows, args.seed)
    trained = trainer_of(args.trainer)(parts[0], parts[1])
    try:
        text = model_text(data.manifest["slot"], trained, data.manifest["trained_with"])
    except ValueError as e:
        raise SystemExit(f"학습 함수가 준 모델이 자리의 모양이 아닙니다({type(e).__name__})") from None
    try:
        run = as_run(args.trainer, data, trained, text, args.seed, parts, started)
    except ValueError as e:  # 글이 든 설정이나 숫자가 아닌 점수
        raise SystemExit(str(e)) from None
    with client:
        run_id, done = Server(client).upload(run)
    args.out.write_text(text, encoding="utf-8")
    print(json.dumps({"run_id": run_id, "done": done, "model_sha256": run.tags["model_sha256"], "measure": dict(run.metrics)}, ensure_ascii=False))
    return run_id


if __name__ == "__main__":
    main()
