"""통합 시험이 함께 쓰는 fixture 데이터와 가짜 임베딩 도우미."""
import json
import math
import unicodedata
import zlib
from pathlib import Path

from rag_shared.embedding import EMBED_DIM, embed_text

FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures" / "retrieval_docs.json").read_text(encoding="utf-8"))
DOCS, CONCEPTS = FIXTURE["documents"], FIXTURE["concepts"]


def fake_vec(text: str) -> list[float]:
    """글자로 정해지는 가짜 단위 벡터: 공백 뺀 글자 두 개씩을 1,024 칸에 셈."""
    s = "".join(unicodedata.normalize("NFC", text).lower().split())
    v = [0.0] * EMBED_DIM
    for a, b in zip(s, s[1:]):
        v[zlib.crc32((a + b).encode()) % EMBED_DIM] += 1.0
    n = math.hypot(*v) or 1.0
    return [x / n for x in v]


class FakeEmbedder:
    def __init__(self, fail: Exception | None = None):
        self.fail = fail

    def embed_query(self, text: str) -> list[float]:
        if self.fail:
            raise self.fail
        return fake_vec(text)

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [fake_vec(t) for t in texts]


def chunk_embed_text(doc: dict, section: str, content: str) -> str:
    return embed_text(doc["title"], None, None, section, content)
