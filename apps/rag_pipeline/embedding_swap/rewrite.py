"""모든 조각의 벡터를 판의 차례대로 다시 씀. 교체(`reembed`)와 되돌리기(`restore`)가 같은 걸음이고, 되돌리기만 백업에 있는 벡터를 씀.

벡터와 끝낸 자리를 한 트랜잭션에 적으므로 어디서 끊겨도 그 다음 판부터 이어짐.
"""
import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import Any

import openai

from rag_pipeline.config import Config
from rag_pipeline.embedding_slots import embedding_slot
from rag_pipeline.embedding_swap import SwapInterrupted, SwapRefused
from rag_pipeline.embedding_swap.backup import OldVectors
from rag_pipeline.embedding_swap.texts import COUNT_SQL, KINDS, Page, Version, pack_vector, pages, unpack_vector, versions_of
from rag_pipeline.swap_gate import SwapRecord, save_record
from rag_shared.embed_check import MIN_COSINE, CheckedEmbedder, EmbeddingModelMismatch, Reference, cosine, same_model

DONE = "done"  # `SwapRecord.stage`: 남은 판이 없음
SAY_EVERY = 1_000
SAMPLES = 8  # 표마다 다시 계산해 볼 조각 수
SAMPLE_SQL = {  # (종류, 뽑는 문장)
    "chunk": ("documents", "SELECT version_id::text AS version_id, section_path, content, embedding FROM chunk ORDER BY random() LIMIT $1"),
    "chunk_history": ("documents", "SELECT version_id::text AS version_id, section_path, content, embedding FROM chunk_history ORDER BY random() LIMIT $1"),
    "law_chunk": ("laws", "SELECT law_version_id::text AS version_id, section_path, content, embedding FROM law_chunk ORDER BY random() LIMIT $1"),
}
LOCK_DOCS_SQL = "SELECT FROM document WHERE doc_id = ANY($1::text[]) ORDER BY doc_id FOR UPDATE"


@dataclass(frozen=True)
class Server:
    """임베딩 서버와, 그 서버가 내야 할 모델의 기준 벡터."""
    client: Any
    reference: Reference
    cfg: Config

    async def check(self) -> None:
        try:
            same = await asyncio.to_thread(same_model, self.client.embed_query, self.reference)
        except openai.OpenAIError as e:
            raise SwapInterrupted(f"임베딩 서버가 답하지 않습니다({type(e).__name__})") from None
        if not same:
            raise self._other_model()

    def _other_model(self) -> SwapRefused:
        return SwapRefused(f"임베딩 서버가 {self.cfg.embed_model} 의 값을 내지 않습니다. 서버의 모델을 확인하세요")

    async def embed(self, conn, texts: Sequence[str]) -> list[list[float]]:
        """묶음마다 그 벡터를 낸 모델을 봄: 도중에 다른 모델로 바뀐 서버의 값을 쓰지 않음."""
        made: list[list[float]] = []
        for batch in batched(texts, self.cfg.embed_batch_size):
            async with embedding_slot(conn, self.cfg.embed_slots):
                made += await self._send(list(batch))
        return made

    async def _send(self, batch: list[str]) -> list[list[float]]:
        try:
            return await asyncio.to_thread(CheckedEmbedder(self.client, self.reference).embed_passages, batch)
        except EmbeddingModelMismatch:
            raise self._other_model() from None
        except (openai.OpenAIError, ValueError) as e:
            raise SwapInterrupted(f"임베딩하지 못했습니다({type(e).__name__})") from None


@dataclass
class Rewriter:
    conn: Any
    server: Server
    say: Callable[[str], None]
    backups: Mapping[str, Path] | None = None  # 종류 → 되받은 백업 파일. 없으면 모두 다시 계산함

    async def run(self, record: SwapRecord) -> SwapRecord:
        for kind in KINDS[KINDS.index(record.stage):] if record.stage != DONE else ():
            old = OldVectors(self.backups[kind], record.after) if self.backups else None
            async for page in pages(self.conn, kind, record.after):
                before, record = record.rewritten, await self._write(record, page, await self._vectors(record, page, old))
                if before // SAY_EVERY < record.rewritten // SAY_EVERY:
                    self.say(f"조각 {record.rewritten}개까지 썼습니다")
            following = (*KINDS, DONE)[KINDS.index(kind) + 1]
            record = await save_record(self.conn, replace(record, stage=following, after=None))
        return record

    async def _vectors(self, record: SwapRecord, page: Page, old: OldVectors | None) -> dict[str, bytes]:
        """조각 번호 → 벡터. 백업에 있는 것은 그대로, 없는 것과 옛 벡터를 쓰면 안 되는 판의 것은 다시 계산."""
        kept = old.upto(page.versions[-1].id) if old else {}
        made: dict[str, bytes] = {}
        missing: list[tuple[str, str]] = []
        for version, chunk_id, text in page.texts():
            vector = None if _purged_after(version, record) else kept.get((version.id, chunk_id))
            if vector is None:
                missing.append((chunk_id, text))
            else:
                made[chunk_id] = vector
        computed = await self.server.embed(self.conn, [text for _, text in missing])
        return made | {chunk_id: pack_vector(vector) for (chunk_id, _), vector in zip(missing, computed, strict=True)}

    async def _write(self, record: SwapRecord, page: Page, vectors: Mapping[str, bytes]) -> SwapRecord:
        async with self.conn.transaction():
            if record.stage == "documents":  # 지난 판을 내리는 대조가 같은 줄을 먼저 잠금: 옛 벡터를 옮겨 적는 사이에 고치지 않게
                await self.conn.execute(LOCK_DOCS_SQL, sorted({version.name for version in page.versions}))
            changed = await self.conn.fetchval("SELECT fn_swap_embeddings($1, $2, $3)", record.stage, list(vectors), list(vectors.values()))
            if changed != len(page.chunks):
                raise SwapInterrupted(f"고친 조각({changed})이 읽은 조각({len(page.chunks)})과 다릅니다. 다른 일이 조각을 쓰고 있습니다")
            return await save_record(self.conn, replace(record, after=page.versions[-1].id, rewritten=record.rewritten + changed))


def _purged_after(version: Version, record: SwapRecord) -> bool:
    """백업한 뒤에 퇴사자의 정보를 지운 판: 옛 벡터에는 지운 글의 흔적이 있음."""
    return version.purged_at is not None and version.purged_at >= datetime.fromisoformat(record.taken_at)


async def why_not_done(conn, server: Server, record: SwapRecord, backups: Mapping[str, Path] | None = None) -> str | None:
    """모두 다시 썼는지. 남은 판 0, 쓴 조각 수 = 지금 조각 수, 벡터가 그 모델의 것. 아니면 까닭.

    백업으로 되돌린 것은 백업과 모두 견줌: 옛 번호의 법령처럼 처음 임베딩한 글을 DB 에서 다시 만들 수 없는 조각이 있음."""
    if record.stage != DONE:
        return "아직 쓰지 않은 판이 있습니다"
    if (total := await conn.fetchval(COUNT_SQL)) != record.rewritten:
        return f"쓴 조각은 {record.rewritten}개인데 지금 조각은 {total}개입니다"
    if backups:
        wrong = sum([await _unlike_backup(conn, record, kind, OldVectors(path)) for kind, path in backups.items()])
        return f"백업과 다른 벡터가 {wrong}개 있습니다" if wrong else None
    samples = [sample for kind, sql in SAMPLE_SQL.values() for sample in await _samples(conn, kind, sql)]
    made = await server.embed(conn, [text for text, _ in samples])
    wrong = sum(cosine(unpack_vector(stored), vector) < MIN_COSINE for (_, stored), vector in zip(samples, made, strict=True))
    return f"뽑아 본 조각 {len(samples)}개 가운데 {wrong}개가 이 모델의 벡터가 아닙니다" if wrong else None


async def _unlike_backup(conn, record: SwapRecord, kind: str, old: OldVectors) -> int:
    wrong = 0
    async for page in pages(conn, kind, vectors=True):
        kept, purged = old.upto(page.versions[-1].id), {version.id for version in page.versions if _purged_after(version, record)}
        wrong += sum(chunk["version_id"] not in purged and kept.get((chunk["version_id"], chunk["chunk_id"]), chunk["embedding"]) != chunk["embedding"]
                     for chunk in page.chunks)
    return wrong


async def _samples(conn, kind: str, sql: str) -> list[tuple[str, bytes]]:
    """(임베딩 입력, 저장된 벡터)."""
    rows = await conn.fetch(sql, SAMPLES)
    versions = await versions_of(conn, kind, [row["version_id"] for row in rows])
    return [(versions[row["version_id"]].text(row), row["embedding"]) for row in rows]
