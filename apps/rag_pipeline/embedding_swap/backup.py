"""교체 직전의 벡터를 파일 둘로 떠 두고(3.5 의 2), 되읽어 같은지 보고, 되돌릴 때 판의 차례대로 꺼냄."""
import asyncio
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from rag_pipeline.embedding_swap import SwapRefused
from rag_pipeline.embedding_swap.texts import KINDS, pages
from rag_pipeline.parquet_file import Content, ParquetWriter, count_content, read_rows
from rag_pipeline.storage import StorageNotFoundError, SwapBackup
from rag_pipeline.swap_gate import SwapRecord

FILES = {"documents": "chunk_vectors.parquet", "laws": "law_chunk_vectors.parquet"}  # 16차 회신 255줄
COLUMNS = {"version_id": "text", "chunk_id": "text", "embedding": "bytes"}
WRITE_ROWS = 1_000  # 파일의 묶음 하나. 되돌릴 때 이만큼씩 메모리에 올림


@contextmanager
def work_folder() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="rag-swap-") as name:  # 0700, 실패해도 지움
        yield Path(name)


async def _write(conn, kind: str, path: Path, metadata: Mapping[str, str]) -> Content:
    waiting: list[dict[str, Any]] = []
    with ParquetWriter(path, COLUMNS, metadata) as out:
        async for page in pages(conn, kind, vectors=True):
            waiting += [{name: chunk[name] for name in COLUMNS} for chunk in page.chunks]
            if len(waiting) >= WRITE_ROWS:
                await asyncio.to_thread(out.write, waiting)
                waiting = []
        if waiting:
            await asyncio.to_thread(out.write, waiting)
    return out.content


async def _write_all(conn, swap_id: str, folder: Path) -> tuple[datetime, dict[str, Content]]:
    """두 파일은 한 시점의 것."""
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        taken_at = await conn.fetchval("SELECT now()")
        metadata = {"swap_id": swap_id, "taken_at": taken_at.isoformat()}
        return taken_at, {kind: await _write(conn, kind, folder / FILES[kind], metadata) for kind in KINDS}


async def take_backup(conn, store: SwapBackup, swap_id: str) -> tuple[datetime, dict[str, dict[str, Any]]]:
    """(뜬 때, 파일마다 주소 · 줄 수 · 해시). 올린 것을 되받아 DB 에서 센 것과 다르면 끝난 것으로 치지 않음."""
    files = {}
    with work_folder() as folder:
        taken_at, written = await _write_all(conn, swap_id, folder)
        for kind, content in written.items():
            uri = await asyncio.to_thread(store.put, swap_id, FILES[kind], folder / FILES[kind])
            files[kind] = {"uri": uri, "rows": content.rows, "sha256": content.sha256}
            (folder / FILES[kind]).unlink()  # 임시 폴더에 큰 파일 둘을 두지 않음
            await fetch_backup(store, swap_id, kind, files[kind], folder)
            (folder / FILES[kind]).unlink()
    return taken_at, files


async def fetch_backup(store: SwapBackup, swap_id: str, kind: str, expected: Mapping[str, Any], folder: Path) -> Path:
    """받아서 줄마다 다시 셈. 없거나 적어 둔 것과 다르면 거절."""
    path = folder / FILES[kind]
    try:
        await asyncio.to_thread(store.fetch, swap_id, FILES[kind], path)
        content = await asyncio.to_thread(count_content, path)
    except StorageNotFoundError:
        raise SwapRefused(f"백업 {FILES[kind]} 이 없습니다(3일이 지나 지워졌을 수 있습니다)") from None
    except ValueError:
        raise SwapRefused(f"백업 {FILES[kind]} 이 깨져 읽을 수 없습니다") from None
    if (content.rows, content.sha256) != (expected["rows"], expected["sha256"]):
        raise SwapRefused(f"백업 {FILES[kind]} 의 줄 수나 해시가 기록과 다릅니다")
    return path


async def fetch_all(store: SwapBackup, record: SwapRecord, folder: Path) -> dict[str, Path]:
    return {kind: await fetch_backup(store, record.swap_id, kind, record.files[kind], folder) for kind in KINDS}


class OldVectors:
    """백업 파일을 앞에서부터 한 번 읽으며 판마다의 벡터를 꺼냄. 파일도 판의 번호 순이라 통째로 올리지 않음."""

    def __init__(self, path: Path, after: str | None = None) -> None:
        """`after` 까지의 판은 이미 되돌렸으므로 읽으면서 버림."""
        self._rows = (row for rows in read_rows(path, WRITE_ROWS) for row in rows if after is None or row["version_id"] > after)
        self._next = next(self._rows, None)

    def upto(self, version_id: str) -> dict[tuple[str, str], bytes]:
        """아직 꺼내지 않은 것 가운데 이 판까지의 (판, 조각) → 벡터."""
        found = {}
        while self._next is not None and self._next["version_id"] <= version_id:
            found[self._next["version_id"], self._next["chunk_id"]] = self._next["embedding"]
            self._next = next(self._rows, None)
        return found
