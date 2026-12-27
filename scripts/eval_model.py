"""평가에서 등록 전의 모델을 켭니다(`--model <모델 파일>`). DB 의 설정과 표는 보지 않습니다. eval_retrieval · eval_qa 가 같이 씁니다."""
import time
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from eval_versions import file_sha256

from rag_api.knowledge_engine import ranking
from rag_api.shared.config import Config
from rag_shared.models import inline
from rag_shared.models.inline import Unusable
from rag_shared.models.store import Held
from rag_shared.policy_settings.model_slot import ModelRef
from rag_shared.policy_settings.search_tuning import SearchTuning


class Trial(NamedTuple):
    ranker: ranking.Ranker | None
    sha256: str | None  # 결과에 적음: 관문이 등록할 파일과 같은지 봄


NO_MODEL = Trial(None, None)


def load(path: Path | None, cfg: Config, tuning: SearchTuning) -> Trial:
    """서버와 같은 검사를 거침. 배운 때와 다른 설정으로 재는 것은 규칙만 잰 것이 되므로 멈춤."""
    if path is None:
        return NO_MODEL
    sha = file_sha256(path)
    try:
        model = inline.parse(path.read_text(encoding="utf-8"))
        return Trial(ranking.ready(Held(ModelRef(version=1, sha256=sha), model), cfg.embed_model, tuning), sha)
    except Unusable as e:
        raise SystemExit(f"{path} 를 켤 수 없습니다: {e.reason}") from None
    except ValueError as e:
        raise SystemExit(f"{path} 는 모델 파일이 아닙니다({type(e).__name__})") from None


class Used:
    """모델이 실제로 정한 찾기의 수와 계산에 걸린 시간."""

    def __init__(self, trial: Trial):
        self.trial, self.ms, self.not_used = trial, [], 0

    def see(self, found) -> None:
        if self.trial.ranker is None or not found.chunks:
            return
        self.not_used += found.ranked_by is None
        started = time.perf_counter()
        try:
            ranking.scores(self.trial.ranker, found.chunks)
        except Unusable:
            return
        self.ms.append((time.perf_counter() - started) * 1000)

    def take(self) -> dict:
        """지금까지 센 것을 꺼냄: 문항 줄에 적어 두면 이어 돌려도 앞의 문항까지 셈."""
        taken = {"not_used": self.not_used, "ms": [round(ms, 3) for ms in self.ms]}
        self.ms, self.not_used = [], 0
        return taken

    def put_back(self, rows: Iterable[dict]) -> None:
        for taken in filter(None, (row.get("model") for row in rows)):
            self.not_used += taken["not_used"]
            self.ms += taken["ms"]

    def summary(self) -> dict:
        """모델을 켜지 않았으면 빈 칸: 앞서 잰 결과와 같은 모양."""
        if self.trial.ranker is None:
            return {}
        ms = sorted(self.ms)
        return {"model": {"searches": len(ms), "not_used": self.not_used, "compute_ms_p95": round(ms[min(len(ms) - 1, int(len(ms) * 0.95))], 3) if ms else None}}


async def law_codes(pool) -> set[str]:
    """재는 DB 의 법령 번호: 사내 결과와 근거에 섞이면 안 됨(26차 3-3 "법령 혼입")."""
    return {row["doc_code"] for row in await pool.fetch("SELECT DISTINCT doc_code FROM law_reference")}
