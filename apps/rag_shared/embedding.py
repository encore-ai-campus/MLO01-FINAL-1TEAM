"""임베딩 클라이언트 (경계 계약 3.1~3.4).

접두어(`query: `·`passage: `)는 이 모듈에서만 붙입니다. 런타임 옵션(`input_type` 등)은 쓰지 않습니다.
"""
import logging
import math
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from openai import APIConnectionError, InternalServerError, OpenAI
from tokenizers import Tokenizer

from rag_shared.embed_tokens import count_embed_tokens

EMBED_DIM = 1024  # chunks.embedding HALFVEC(1024). 모델 출력 2,048 의 앞부분(MRL)


def embed_text(title: str, chapter_id: str | None, chapter_name: str | None, section_path: str, content: str) -> str:
    """문서 조각 입력(3.2). 정제 스크립트 `build_pgvector_chunks.py` 의 `embed_header` 와 같은 모양.
    장 키는 없을 때(None)만 기본값이고, 빈 문자열은 스크립트처럼 그대로 씀."""
    return f"[{title} | {'ch00' if chapter_id is None else chapter_id} {'공통·미분류' if chapter_name is None else chapter_name} | {section_path}]\n{content}"


def version_embed_text(head: Mapping[str, Any], section_path: str, content: str) -> str:
    """저장된 문서 조각의 입력을 그 판의 머리말(5.1)로 다시 만듦(3.2)."""
    return embed_text(head.get("title") or "", head.get("chapter_id"), head.get("chapter_name"), section_path, content)


def _query(text: str) -> str:
    return "query: " + unicodedata.normalize("NFC", text)


def _to_unit(vec: list[float]) -> list[float]:
    """앞 1,024 개로 자르고 길이 1 로 맞춤(3.3)."""
    if len(vec) < EMBED_DIM:
        raise ValueError(f"임베딩 차원 {len(vec)} < {EMBED_DIM}")
    if not all(map(math.isfinite, vec)):
        raise ValueError("임베딩에 NaN·inf 가 있음")
    vec = vec[:EMBED_DIM]
    norm = math.hypot(*vec)
    if norm == 0:
        raise ValueError("임베딩 벡터 길이가 0")
    return [x / norm for x in vec]


def is_unanswered(exc: Exception) -> bool:
    """접속 실패 · 시간 초과 · 5xx."""
    return isinstance(exc, (TimeoutError, APIConnectionError, InternalServerError))


class OpenAIEmbeddingClient:
    """OpenAI 호환 `/v1/embeddings`(Ollama·vLLM). 실패·시간 초과는 예외로 올립니다(서버는 키워드로 줄임)."""

    def __init__(self, base_url: str, model: str, timeout_s: float, api_key: str = "unused", client: OpenAI | None = None,
                 tokenizer: Tokenizer | None = None, max_tokens: int = 1024):
        """문서 조각을 임베딩하는 쪽(파이프라인·시드)은 `tokenizer` 를 넘겨 넣기 전 길이를 확인합니다(3.4). 질문만 임베딩하는 서버는 넘기지 않음."""
        self._model = model
        self._tok, self._max_tokens = tokenizer, max_tokens
        # 재시도하지 않음: 서버는 바로 장애 시 대체 처리(is_fallback)로, 파이프라인은 다음 실행에서 다시 함(3.4)
        self._client = client or OpenAI(base_url=base_url, api_key=api_key, timeout=timeout_s, max_retries=0)

    def _embed(self, inputs: list[str]) -> list[list[float]]:
        # SDK 기본값 base64 는 런타임마다 지원이 달라 float 로 받음
        resp = self._client.embeddings.create(model=self._model, input=inputs, encoding_format="float")
        if len(resp.data) != len(inputs):
            raise ValueError(f"임베딩 {len(resp.data)}개, 입력 {len(inputs)}개")
        return [_to_unit(d.embedding) for d in sorted(resp.data, key=lambda d: d.index)]

    def embed_query(self, text: str) -> list[float]:
        """원래 질문(NFC 만). Kiwi 토큰이 아님(3.2)."""
        return self._embed([_query(text)])[0]

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return self.embed_mixed(texts)

    def embed_mixed(self, texts: list[str], queries: Sequence[str] = ()) -> list[list[float]]:
        """조각과 질문을 한 요청에: 요청 하나는 모델 하나가 답함. 조각의 벡터 뒤에 질문의 벡터.
        `texts` 는 `embed_text` 결과. 토크나이저가 있으면 상한을 넘는 조각 수를 기록만 함(막지 않음, 3.4)."""
        if self._tok is not None and (over := sum(count_embed_tokens(self._tok, t) > self._max_tokens for t in texts)):
            logging.getLogger(__name__).warning("임베딩 입력이 %d 토큰을 넘는 조각 %d개", self._max_tokens, over)
        return self._embed(["passage: " + t for t in texts] + [_query(q) for q in queries]) if texts else []
