"""퇴사자 폐기: 가린 글의 벡터를 다시 계산하는 자리."""
import asyncio
import logging
from collections.abc import Collection

import asyncpg

from rag_pipeline.config import Config
from rag_pipeline.embedding_slots import batches, embedding_slot, load_embedder
from rag_pipeline.jobs import JobConfigError
from rag_pipeline.offboarding.places import CannotPurge
from rag_pipeline.swap_gate import Model, require_stored_model
from rag_shared.embed_check import EmbeddingModelMismatch

log = logging.getLogger(__name__)


class Embedding:
    """처음 필요할 때 연결함: 원본에서만 찾은 문서는 임베딩이 필요 없음. 한 번 실패하면 이번 실행에서는 더 부르지 않음."""

    def __init__(self, conn, cfg: Config) -> None:
        self.conn, self.cfg, self.client, self.down = conn, cfg, None, False

    async def __call__(self, texts: Collection[str]) -> list[list[float]]:
        if texts and self.client is None:
            self.client = await self._connect()
        vectors: list[list[float]] = []
        for part in batches(self.client, list(texts)):
            vectors += await self._embed(part)
        return vectors

    async def _connect(self):
        try:
            model = Model.of(self.cfg)
            await require_stored_model(self.conn, model.reference_sha256, model.tokenizer_sha256)
            return (await asyncio.to_thread(load_embedder, self.cfg))[1]
        except (ValueError, OSError) as e:  # 다른 모델, 토크나이저 파일이 없거나 다름
            raise JobConfigError(f"임베딩을 쓸 수 없습니다({type(e).__name__})") from None

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        if self.down:
            raise CannotPurge("TEMP:EMBED")
        try:
            async with embedding_slot(self.conn, self.cfg.embed_slots):
                return await asyncio.to_thread(self.client.embed_passages, texts)
        except EmbeddingModelMismatch as e:
            raise JobConfigError(f"임베딩을 쓸 수 없습니다({type(e).__name__})") from None
        except asyncpg.PostgresError:
            raise
        except Exception as e:  # noqa: BLE001  서버가 답하지 않음 · 답의 모양이 틀림
            self.down = True
            log.warning("임베딩 서버가 답하지 않아 DB 의 글을 가리지 못함", extra={"event": "offboarding.embed_down", "code": type(e).__name__})
            raise CannotPurge("TEMP:EMBED") from None
