"""임베딩 서버가 약속한 모델의 값을 내는지 시작할 때 봄(저장하는 쪽은 그때 답이 없었으면 첫 묶음 앞에서 다시)(12차 S-3 `revision 5b0494e8`, 경계 계약 3.1).

서버가 알리는 모델 이름은 설치마다 달라 믿지 않고, 고정 글을 임베딩해 공식 가중치로 만든 벡터와 견줌. 기준은 `embed_reference.json`(회사 자료가 아닌 글)이고,
모델을 바꾸는 회사(3.5)는 `EMBED_REFERENCE_PATH` 로 자기 기준 파일을 가리킴.
"""
import hashlib
import json
import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path(__file__).with_name("embed_reference.json")
# 2026-12-27 에 잰 가장 낮은 코사인: 같은 모델의 8비트 양자화 0.99996, 4비트로 거칠게 반올림 0.983. 이 모델의 바탕 모델 0.924, 앞 세대(KURE-v1) 0 근처
MIN_COSINE = 0.98
MISMATCH = "임베딩 서버의 모델이나 판이 기준과 다릅니다"
log = logging.getLogger(__name__)


class EmbeddingModelMismatch(ValueError):
    """임베딩 서버가 다른 모델이나 다른 판의 값을 냄."""


@dataclass(frozen=True)
class Reference:
    """`embed_query` 로 만든 고정 글의 벡터."""
    texts: tuple[str, ...]
    vectors: tuple[tuple[float, ...], ...]

    @property
    def digest(self) -> str:
        """글과 벡터의 지문. 파일의 띄어쓰기나 모델 이름 칸에는 매이지 않음."""
        return hashlib.sha256(json.dumps([self.texts, self.vectors], ensure_ascii=False).encode()).hexdigest()

    def usable(self) -> bool:
        return bool(self.texts) and all(any(v) and all(map(math.isfinite, v)) for v in self.vectors)


def load_reference(path: str | Path = "") -> Reference:
    """빈 경로면 패키지 안 파일. 없거나 틀린 파일은 ValueError(글에 경로 · 내용을 넣지 않음)."""
    try:
        items = json.loads(Path(path or DEFAULT_PATH).read_text(encoding="utf-8"))["items"]
        found = Reference(tuple(str(i["text"]) for i in items), tuple(tuple(map(float, i["vector"])) for i in items))
    except (OSError, ValueError, KeyError, TypeError):
        found = None
    if found is None or not found.usable():
        raise ValueError("EMBED_REFERENCE_PATH: 임베딩 기준 파일을 읽을 수 없거나 모양이 틀립니다")
    return found


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """셀 수 없는 값(`NaN`)은 가장 먼 것으로: `min` 과 크기 비교는 `NaN` 을 지나침."""
    value = sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))
    return value if math.isfinite(value) else -1.0


def lowest_cosine(embed_query: Callable[[str], Sequence[float]], reference: Reference) -> float:
    """기준 벡터와의 가장 낮은 코사인. 답이 약속한 모양(차원 · 유한한 값)이 아니면 -1. 서버가 답하지 않은 예외는 그대로."""
    try:
        return min(cosine(embed_query(text), vector) for text, vector in zip(reference.texts, reference.vectors, strict=True))
    except ValueError:
        return -1.0


def same_model(embed_query: Callable[[str], Sequence[float]], reference: Reference) -> bool:
    """기준과 같은 모델인지. 다르면 운영 로그에 오류 한 줄. 서버가 답하지 않은 예외는 그대로."""
    lowest = lowest_cosine(embed_query, reference)
    if lowest < MIN_COSINE:
        log.error("임베딩 서버의 모델이나 판이 기준과 다름(코사인 %.4f, 기준 %s)", lowest, MIN_COSINE, extra={"event": "startup.embed_mismatch"})
    return lowest >= MIN_COSINE


def same_model_at_start(embed_query: Callable[[str], Sequence[float]], reference: Reference) -> bool | None:
    """시작할 때. 서버가 답하지 않거나 전송 정책이 막으면 None(판정하지 않음). 같은 기계의 서버에는 모델을 미리 올리는 첫 호출이기도 함."""
    try:
        return same_model(embed_query, reference)
    except Exception as e:  # 예외 글은 남기지 않음(값이 들 수 있음, logs.py)
        log.warning("임베딩 서버의 모델을 확인하지 못함: %s", type(e).__name__, extra={"event": "startup.embed_unchecked", "code": type(e).__name__})
        return None


@dataclass
class _Unjudged:
    """시작할 때 판정하지 못한 임베딩 연결: 첫 묶음을 보내기 전에 한 번 더 봄. 그때도 답하지 않으면 임베딩이 실패한 것과 같은 예외."""
    client: Any
    reference: Reference
    judged: bool = field(default=False, init=False)

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        if not self.judged:
            if not same_model(self.client.embed_query, self.reference):
                raise EmbeddingModelMismatch(MISMATCH)
            self.judged = True
        return self.client.embed_passages(texts)


def require_model(client, path: str | Path = ""):
    """벡터를 저장하는 쪽(워커 · 팩과 법령 설치 · 팩 만들기)이 쓸 임베딩 연결. 다른 모델이면 예외: 틀린 벡터가 섞이면 전체를 다시 임베딩해야 함."""
    reference = load_reference(path)
    same = same_model_at_start(client.embed_query, reference)
    if same is False:
        raise EmbeddingModelMismatch(MISMATCH)
    return client if same else _Unjudged(client, reference)
