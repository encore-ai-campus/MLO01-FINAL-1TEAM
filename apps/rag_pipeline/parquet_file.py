"""Parquet 파일을 나눠 쓰고 나눠 읽음. `pyarrow` 를 부르는 곳은 이 파일 하나. 무엇을 담는지(표 · 문서 · 등급)는 모름.

내용 해시는 Arrow 로 바꾸기 전의 값으로 셈: 파일을 되읽어 센 것과 같으면 바꾸면서 잃은 것이 없음. 줄의 차례가 들어가고, 몇 줄씩 나눴는지는 들어가지 않음.
"""
import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

BATCH_ROWS = 10_000
ROWS, CONTENT_SHA256 = "rows", "content_sha256"  # 파일 메타에 늘 적는 두 이름
TYPES = {
    "text": pa.string(),
    "int": pa.int64(),
    "float": pa.float64(),
    "bool": pa.bool_(),
    "time": pa.timestamp("us", tz="Asia/Seoul"),
    "texts": pa.list_(pa.string()),
    "bytes": pa.binary(),
}


@dataclass(frozen=True)
class Content:
    rows: int
    sha256: str


def _plain(value: object) -> str:
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).isoformat(timespec="microseconds")
    raise ValueError(f"Parquet 에 담지 못하는 값: {type(value).__name__}")  # 시간대가 없는 시각은 Arrow 가 말없이 UTC 로 읽음


class ContentCounter:
    """줄 수와 내용 해시. 줄은 칸 이름 → 값이고 칸의 차례는 상관없음."""

    def __init__(self) -> None:
        self._rows, self._hash = 0, hashlib.sha256()

    def add(self, rows: Sequence[Mapping[str, Any]]) -> None:
        for row in rows:
            self._hash.update(json.dumps(dict(row), ensure_ascii=False, sort_keys=True, default=_plain).encode() + b"\n")
        self._rows += len(rows)

    @property
    def content(self) -> Content:
        return Content(self._rows, self._hash.hexdigest())


class ParquetWriter:
    """`with ParquetWriter(path, {"칸": "text"}, {"이름": "값"}) as out: out.write(줄들)`. 끝나면 `out.content`. 중간에 실패하면 파일을 남기지 않음."""

    def __init__(self, path: Path, columns: Mapping[str, str], metadata: Mapping[str, str]) -> None:
        self._path, self._metadata, self._counter = path, dict(metadata), ContentCounter()
        self._schema = pa.schema([(name, TYPES[kind]) for name, kind in columns.items()])
        self._binary = {name for name, kind in columns.items() if kind == "bytes"}
        self._writer = pq.ParquetWriter(path, self._schema, compression="zstd")

    def __enter__(self) -> "ParquetWriter":
        return self

    def __exit__(self, failed: type[BaseException] | None, *_: object) -> None:
        try:
            if failed is None:
                self._writer.add_key_value_metadata(
                    self._metadata | {ROWS: str(self.content.rows), CONTENT_SHA256: self.content.sha256})
        finally:
            self._writer.close()
            if failed is not None:
                self._path.unlink(missing_ok=True)

    def write(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """줄마다 칸이 `columns` 와 같아야 함: Arrow 는 모르는 칸을 버리고 없는 칸을 비워 두므로 먼저 봄."""
        names = set(self._schema.names)
        if any(set(row.keys()) != names for row in rows):
            raise ValueError("줄의 칸이 정한 칸과 다름")
        if any(isinstance(value, bytes) and name not in self._binary for row in rows for name, value in row.items()):
            raise ValueError("Parquet 에 담지 못하는 값: bytes")  # Arrow 는 글 칸에 말없이 받음
        self._counter.add(rows)
        self._writer.write_batch(pa.RecordBatch.from_pylist([dict(row) for row in rows], schema=self._schema))

    @property
    def content(self) -> Content:
        return self._counter.content


def _opened(path: Path) -> pq.ParquetFile:
    return pq.ParquetFile(path, pre_buffer=False)  # 기본값은 읽을 것을 미리 모두 메모리에 올림


def read_rows(path: Path, batch_rows: int = BATCH_ROWS) -> Iterator[list[dict[str, Any]]]:
    with _opened(path) as file:
        for batch in file.iter_batches(batch_size=batch_rows):
            yield batch.to_pylist()


def read_metadata(path: Path) -> dict[str, str]:
    with _opened(path) as file:
        return {k.decode(): v.decode() for k, v in (file.metadata.metadata or {}).items() if k != b"ARROW:schema"}


def count_content(path: Path) -> Content:
    """파일의 줄을 되읽어 셈. 메타에 적힌 수를 믿지 않음. 깨진 파일은 ValueError."""
    counter = ContentCounter()
    try:
        for rows in read_rows(path):
            counter.add(rows)
    except (pa.ArrowException, OSError) as e:
        raise ValueError(f"Parquet 을 읽을 수 없음({type(e).__name__})") from None
    return counter.content
