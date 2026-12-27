"""시험용 작은 모델(제품에는 모델이 없음): 특징 함수, 모델 파일의 글, 표에 넣기. 단위 · 통합 시험이 같이 씀."""
import dataclasses
import hashlib
import json

from rag_shared.models import trained_with
from rag_shared.models.slots import SLOTS, Features
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.model_slot import ModelChoice, ModelRef

NAMES = ("rrf", "cosine", "keyword_rank", "vector_rank")
FEATURES = Features(NAMES, lambda found: [[c.get(name, 0.0 if name in ("rrf", "cosine") else 99) for name in NAMES] for c in found])
INSERT = ("INSERT INTO model_artifact (slot, version, kind, content, sha256, mlflow_run_id, gate, trained_with)"
          " VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, '{}')")


def open_slot(monkeypatch, features=FEATURES) -> None:
    """`ranking` 에 시험용 특징을 붙임."""
    monkeypatch.setitem(SLOTS, "ranking", dataclasses.replace(SLOTS["ranking"], features=features))


def trained(embed_model: str, tuning=DEFAULTS["search_tuning"], dictionary=()) -> dict:
    return {"embedding": trained_with.of_embedding(embed_model), "search_tuning": trained_with.of_tuning(tuning), "dictionary": trained_with.of_dictionary(dictionary)}


def model_text(embed_model: str = "m", **changes) -> str:
    """규칙과 거꾸로 세우는 모델: RRF 가 낮을수록 높은 점수."""
    return json.dumps({"slot": "ranking", "features": NAMES, "weights": [-1.0, 0.0, 0.0, 0.0], "trained_with": trained(embed_model)} | changes)


def ref(text: str, version: int = 1) -> ModelRef:
    return ModelRef(version=version, sha256=hashlib.sha256(text.encode()).hexdigest())


def chosen(champion: ModelRef | None = None, shadow: ModelRef | None = None) -> dict:
    return ModelChoice(champion=champion, shadow=shadow).model_dump(mode="json")


async def register(conn, text: str, version: int = 1, *, slot: str = "ranking", kind: str = "inline", passed: bool = True) -> ModelRef:
    """관문을 지난 것처럼 표에 바로 넣음."""
    made = ref(text, version)
    await conn.execute(INSERT, slot, version, kind, text, made.sha256, f"{version:032x}", json.dumps({"passed": passed, "checks": [{"name": "trial", "ok": passed}]}))
    return made
