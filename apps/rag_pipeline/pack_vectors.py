"""팩이 담아 온 임베딩: 16비트 실수(리틀 엔디언)를 청크 파일과 같은 순서로 이어 붙인 파일 하나. 팩의 종류에 매이지 않음."""
import asyncio
import hashlib
import math
import struct
from collections.abc import Iterable, Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

from rag_pipeline.embedding_slots import embedding_slot
from rag_shared.embedding import EMBED_DIM

SAMPLES = 4  # 서버의 값과 견줄 청크 수
MIN_COSINE = 0.98  # 같은 모델이면 실행 환경 · 양자화가 달라도 이보다 가깝고, 다른 모델이면 0 에 가까움
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_ROW = struct.Struct(f"<{EMBED_DIM}e")


class VectorInfo(BaseModel):
    """`manifest.json` 의 `vectors`. 모델 이름은 서버마다 다르게 적어 알림일 뿐이고, 맞는지는 `matches` 가 값으로 봄."""
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    file: str  # `files` 의 이름 하나
    model: str
    revision: str
    tokenizer_sha256: Sha256
    input_sha256: Sha256  # 벡터를 만든 글의 지문(`input_digest`)
    dimension: Literal[EMBED_DIM]
    dtype: Literal["float16"]


def input_digest(texts: Iterable[str]) -> str:
    """입력 글마다의 SHA-256(32바이트)을 청크 순서로 이은 것의 SHA-256. 팩을 만드는 쪽은 벡터를 계산하거나 가져올 때 쓴 글로 적음:
    청크 글을 고치고 벡터를 그대로 두면 `load_pack` 의 값과 달라짐."""
    whole = hashlib.sha256()
    for text in texts:
        whole.update(hashlib.sha256(text.encode()).digest())
    return whole.hexdigest()


def read_vectors(raw: bytes, chunk_ids: Sequence[str]) -> dict[str, bytes]:
    """청크 ID → 벡터 한 줄. 수 · 차원 · 유한한 값을 확인함."""
    if len(raw) != len(chunk_ids) * _ROW.size:
        raise ValueError("pack vectors do not match the chunk file")
    rows = {key: raw[i * _ROW.size:(i + 1) * _ROW.size] for i, key in enumerate(chunk_ids)}
    for row in rows.values():
        values = _ROW.unpack(row)
        if not all(map(math.isfinite, values)) or not any(values):
            raise ValueError("pack vector is not finite or has no length")
    return rows


def vector_row(values: Iterable[float]) -> bytes:
    """파일에 적는 벡터 한 줄."""
    return _ROW.pack(*values)


def vector_text(row: bytes) -> str:
    """`halfvec` 의 글자 꼴. 다섯 자리면 16비트 값이 그대로 되살아남."""
    return "[" + ",".join(f"{x:.5g}" for x in _ROW.unpack(row)) + "]"


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """셀 수 없는 값(`NaN`)은 가장 먼 것으로: `min` 과 크기 비교는 `NaN` 을 지나침."""
    value = sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))
    return value if math.isfinite(value) else -1.0


async def lowest_cosine(conn, chunks: Sequence[tuple[bytes, str]], embedder, slots: int) -> float:
    """(담아 온 벡터, 입력 글) 가운데 고르게 몇 개를 이 서버에서 계산해 견줌. 가장 낮은 코사인."""
    sample = chunks[::max(1, len(chunks) // SAMPLES)][:SAMPLES]
    async with embedding_slot(conn, slots):
        made = await asyncio.to_thread(embedder.embed_passages, [text for _, text in sample])
    return min(_cosine(_ROW.unpack(packed), vector) for (packed, _), vector in zip(sample, made, strict=True))
