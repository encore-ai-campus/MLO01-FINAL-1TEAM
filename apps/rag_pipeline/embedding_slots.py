"""The shared PostgreSQL embedding budget for worker and pack installer."""
import asyncio
from contextlib import asynccontextmanager

from rag_pipeline.config import DEFAULT_EMBED_BATCH_SIZE

EMBED_BATCH = DEFAULT_EMBED_BATCH_SIZE


@asynccontextmanager
async def embedding_slot(conn, slots):
    while True:
        for k in range(1, slots + 1):
            if await conn.fetchval("SELECT pg_try_advisory_lock(3, $1)", k):
                try:
                    yield
                finally:
                    await conn.execute("SELECT pg_advisory_unlock(3, $1)", k)
                return
        await asyncio.sleep(0.2)
