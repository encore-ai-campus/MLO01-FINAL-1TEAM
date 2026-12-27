"""파이프라인이 임베딩을 쓰는 법: 설정에서 만드는 자리 하나와, PostgreSQL 로 나누는 몫."""
import asyncio
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager
from time import monotonic

from rag_pipeline.config import Config
from rag_shared import embed_tokens, metrics
from rag_shared.embed_check import BATCH, require_model
from rag_shared.embedding import OpenAIEmbeddingClient


def batches(embedder, items: Sequence) -> Iterator[list]:
    """요청 하나씩으로 나눔. 몇 개씩인지를 정하는 한 곳: 함께 가는 기준 글까지 세어 `EMBED_BATCH_SIZE` 를 넘지 않게."""
    size = getattr(embedder, "passages_per_request", BATCH)  # 시험의 가짜는 기준 글을 보내지 않음
    for start in range(0, len(items), size):
        yield list(items[start:start + size])


def embed_client(cfg: Config):
    """(토크나이저, 임베딩 연결). 토크나이저 파일이 없거나 판이 다르면 예외. 서버가 어느 모델인지는 보지 않음."""
    tokenizer = embed_tokens.load_verified_tokenizer(cfg.embed_tokenizer_path, cfg.embed_tokenizer_sha256)
    client = OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, cfg.embed_timeout_s, cfg.embed_api_key,
                                   tokenizer=tokenizer, max_tokens=cfg.embed_max_tokens)
    return tokenizer, client


def load_embedder(cfg: Config):
    """(토크나이저, 임베딩 연결). 임베딩 서버가 다른 모델의 값을 내도 예외."""
    tokenizer, client = embed_client(cfg)
    return tokenizer, require_model(client, cfg.embed_reference_path, cfg.embed_batch_size)


@asynccontextmanager
async def embedding_slot(conn, slots):
    started = monotonic()
    while True:
        for k in range(1, slots + 1):
            if await conn.fetchval("SELECT pg_try_advisory_lock(3, $1)", k):
                try:
                    metrics.embed_slot_waited(monotonic() - started)
                    yield
                finally:
                    await conn.execute("SELECT pg_advisory_unlock(3, $1)", k)
                return
        await asyncio.sleep(0.2)
