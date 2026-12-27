"""`ranking` 자리: 합친 후보의 차례를 모델이 정함. 모델이 못 쓰게 되면 질문 하나 전체를 규칙의 차례로 둠."""
import logging
import math
import time
from dataclasses import dataclass

from rag_api.knowledge_engine.types import RetrievedChunk
from rag_shared import metrics
from rag_shared.models import inline, trained_with
from rag_shared.models.inline import InlineModel, Unusable
from rag_shared.models.slots import SLOTS
from rag_shared.models.store import Held, usable
from rag_shared.policy_settings.search_tuning import SearchTuning

log = logging.getLogger(__name__)
SLOT = "ranking"


@dataclass(frozen=True)
class Ranker:
    version: int
    model: InlineModel


def number(value: float | None, digits: int = 4) -> float | None:
    """DB 의 JSON 은 NaN · 무한을 받지 않음. 그 값 하나만 비움(줄이 통째로 빠지지 않게). 참 · 거짓(판정 조각)은 그대로."""
    if value is None or isinstance(value, bool):
        return value
    return round(value, digits) if math.isfinite(value) else None


def numbers(chunk: RetrievedChunk) -> dict[str, float]:
    """후보 하나의 숫자. 답변 기록에 적는 값이고 모델도 이것만 봄: 학습할 때와 같은 반올림. 없는 값은 빠짐."""
    scores = {"bm25": number(chunk.bm25), "keyword_rank": chunk.keyword_rank, "cosine": number(chunk.cosine),
              "vector_rank": chunk.vector_rank, "graph_rank": chunk.graph_rank, "rrf": number(chunk.rrf, 6)}
    return {k: v for k, v in scores.items() if v is not None}


def ready(held: Held | None, embed_model: str, tuning: SearchTuning) -> Ranker | None:
    """배운 때와 지금이 같으면 쓸 모델. 다르면 그 까닭으로 `Unusable`."""
    if held is None:
        return None
    model = usable(SLOT, held)
    if model is None:
        raise Unusable(held.reason or "missing")
    features = SLOTS[SLOT].features
    if features is None or model.features != features.names:
        raise Unusable("features")
    if model.trained_with.embedding != trained_with.of_embedding(embed_model):
        raise Unusable("embedding")
    if model.trained_with.search_tuning != trained_with.of_tuning(tuning):
        raise Unusable("tuning")
    return Ranker(held.ref.version, model)


def scores(ranker: Ranker, chunks: list[RetrievedChunk]) -> list[float]:
    """후보마다의 점수. 쓸 수 없으면 `Unusable`."""
    started = time.monotonic()
    try:
        rows = SLOTS[SLOT].features.measure([numbers(c) for c in chunks])
        if len(rows) != len(chunks):
            raise ValueError("one row per candidate")
        return inline.score(ranker.model, rows, started)
    except Unusable:
        raise
    except Exception as e:  # 특징 함수의 오류
        log.warning("모델의 특징을 셈하지 못해 규칙의 차례로 둠: %s", type(e).__name__, extra={"event": "model.failed", "code": type(e).__name__})
        raise Unusable("error") from None


def by_score(chunks: list[RetrievedChunk], found: list[float]) -> list[RetrievedChunk]:
    """점수가 같으면 공식 사규 먼저, 그다음은 받은 차례(7차 회신 1절의 동점 규칙과 같음)."""
    order = sorted(range(len(chunks)), key=lambda i: (-found[i], chunks[i].doc.source_tier != 1, i))
    return [chunks[i] for i in order]


def reorder(ranker: Ranker | None, chunks: list[RetrievedChunk], *, degraded: bool) -> list[RetrievedChunk] | None:
    """모델의 차례. 쓸 수 없으면 None(규칙의 차례). `degraded` 는 채널 하나가 죽어 숫자가 빠졌는지."""
    if ranker is None or not chunks:
        return None
    try:
        if degraded:
            raise Unusable("channel")
        return by_score(chunks, scores(ranker, chunks))
    except Unusable as e:
        metrics.model_skipped(SLOT, e.reason)
        return None
