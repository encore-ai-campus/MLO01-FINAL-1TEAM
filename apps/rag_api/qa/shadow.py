"""그림자: 새 모델이 같은 후보를 어떤 차례로 세웠을지 점수만 셈. 응답을 돌려준 뒤에 돌고, 답변 기록에 그 숫자만 더함. 답은 바뀌지 않음."""
import logging

from rag_api.knowledge_engine import ranking
from rag_api.qa.trail import AnswerTrail
from rag_shared import metrics
from rag_shared.models.inline import Unusable
from rag_shared.policy.protection import derivable
from rag_shared.policy_settings.answer_evidence import AnswerEvidence

log = logging.getLogger(__name__)


def measure(trail: AnswerTrail, ranker: ranking.Ranker, evidence: AnswerEvidence) -> None:
    """찾기마다의 점수를 `trail` 에 둠. 셈하지 못하면 그 칸만 비고 기록은 그대로 남음."""
    if not trail.attempts:  # 찾지 않고 끝난 답변
        return
    try:
        found = _scores(trail, ranker)
    except Unusable as e:
        metrics.model_skipped(ranking.SLOT, e.reason, shadow=True)
        return
    except Exception as e:  # 기록까지 잃지 않게
        log.warning("그림자를 셈하지 못함: %s", type(e).__name__, extra={"event": "model.shadow_failed", "trace_id": trail.trace_id, "code": type(e).__name__})
        metrics.model_skipped(ranking.SLOT, "error", shadow=True)
        return
    for attempt, scores in zip(trail.attempts, found, strict=True):
        attempt.shadow = scores
    trail.shadow_version = ranker.version
    chunks, handed = trail.attempts[-1].found.chunks, evidence.evidence_chunks
    if chunks:
        same = {c.chunk_id for c in chunks[:handed]} == {c.chunk_id for c in ranking.by_score(chunks, found[-1])[:handed]}
        metrics.model_shadow(ranking.SLOT, same)


def _scores(trail: AnswerTrail, ranker: ranking.Ranker) -> list[list[float]]:
    results = [attempt.found for attempt in trail.attempts]
    if any(result.status.is_fallback for result in results):
        raise Unusable("channel")
    if not all(derivable(chunk.doc.security_level) for result in results for chunk in result.chunks):  # 등급을 모르는 것도
        raise Unusable("grade_a")
    return [ranking.scores(ranker, result.chunks) for result in results]
