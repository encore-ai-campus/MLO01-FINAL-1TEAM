"""Parquet 파일을 나눠 쓰고 나눠 읽음. `pyarrow` 를 부르는 곳은 이 파일 하나. 무엇을 담는지(표 · 문서 · 등급)는 모름.

내용 해시는 Arrow 로 바꾸기 전의 값으로 셈: 파일을 되읽어 센 것과 같으면 바꾸면서 잃은 것이 없음. 줄의 차례가 들어가고, 몇 줄씩 나눴는지는 들어가지 않음.
"""
import hashlib
import json
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

MEDIA_TYPE = "application/vnd.apache.parquet"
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


def file_sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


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
    with _unread_is_value_error(), _opened(path) as file:
        for batch in file.iter_batches(batch_size=batch_rows):
            yield batch.to_pylist()


def read_column(path: Path, name: str) -> Iterator[list[Any]]:
    """칸 하나만."""
    with _unread_is_value_error(broken=(KeyError, IndexError)), _opened(path) as file:
        for batch in file.iter_batches(batch_size=BATCH_ROWS, columns=[name]):
            yield batch.column(0).to_pylist()


def read_metadata(path: Path) -> dict[str, str]:
    with _unread_is_value_error(broken=(UnicodeDecodeError,)), _opened(path) as file:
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


class UnreadParquet(ValueError):
    """끝까지 읽거나 쓰지 못함(메모리 · 디스크). 파일이 어떤지는 모름."""


class BrokenParquet(UnreadParquet):
    """파일의 내용이 깨짐. 다시 읽어도 같음."""


class RowsDiffer(ValueError):
    """끝까지 읽었고 줄이 다름."""


@contextmanager
def _unread_is_value_error(*, broken: tuple[type[Exception], ...] = ()) -> Iterator[None]:
    try:
        yield
    except broken as e:
        raise BrokenParquet(f"Parquet 을 다루지 못함({type(e).__name__})") from None
    except (pa.ArrowException, OSError) as e:
        # Arrow 는 깨진 쪽도 OSError 로 알림. 운영체제의 오류에만 번호가 있음
        kind = UnreadParquet if isinstance(e, MemoryError) or getattr(e, "errno", None) else BrokenParquet
        raise kind(f"Parquet 을 다루지 못함({type(e).__name__})") from None


def stored_shape(path: Path) -> tuple:
    """칸마다 이름 · 저장된 형 · 비울 수 있는지. 이것이 같은 파일끼리만 이을 수 있음."""
    with _unread_is_value_error(), _opened(path) as file:
        columns = map(file.schema.column, range(len(file.schema)))
        return tuple((c.path, c.physical_type, str(c.logical_type), c.length, c.max_definition_level, c.max_repetition_level) for c in columns)


def row_count(path: Path) -> int:
    with _unread_is_value_error(), _opened(path) as file:
        return file.metadata.num_rows


def _batches(path: Path) -> Iterator[pa.RecordBatch]:
    with _opened(path) as file:
        yield from file.iter_batches(batch_size=BATCH_ROWS)


def is_broken(path: Path) -> bool:
    """끝까지 읽어 봄. 메모리나 디스크 탓에 읽지 못하면 UnreadParquet."""
    try:
        with _unread_is_value_error():
            deque(_batches(path), maxlen=0)
    except BrokenParquet:
        return True
    return False


def _tables(paths: Sequence[Path]) -> Iterator[pa.Table]:
    """파일들의 줄을 이어 `BATCH_ROWS` 줄쯤씩. 작은 파일마다 묶음(row group)이 하나씩 생기지 않게."""
    held, rows = [], 0
    for batch in chain.from_iterable(map(_batches, paths)):
        held.append(batch)
        rows += batch.num_rows
        if rows >= BATCH_ROWS:
            yield pa.Table.from_batches(held)
            held, rows = [], 0
    if held:
        yield pa.Table.from_batches(held)


@_unread_is_value_error()
def join_files(paths: Sequence[Path], to: Path, metadata: Mapping[str, str]) -> None:
    """`stored_shape` 가 같은 파일들의 줄을 차례대로 한 파일로. 칸의 형은 그대로(Flink 는 시각을 INT96 으로 씀). 줄의 뜻은 모름."""
    with _opened(paths[0]) as first:
        schema = first.schema_arrow
    int96 = any(column[1] == "INT96" for column in stored_shape(paths[0]))
    with pq.ParquetWriter(to, schema, use_deprecated_int96_timestamps=int96) as writer:
        for table in _tables(paths):
            writer.write_table(table)
        writer.add_key_value_metadata(dict(metadata))


class _Reader:
    """파일 하나를 앞에서부터 원하는 줄 수만큼씩."""

    def __init__(self, file: pq.ParquetFile) -> None:
        self._batches, self._rest = file.iter_batches(batch_size=BATCH_ROWS), pa.Table.from_batches([], file.schema_arrow)

    def take(self, rows: int) -> pa.Table:
        while self._rest.num_rows < rows and (batch := next(self._batches, None)) is not None:
            self._rest = pa.concat_tables([self._rest, pa.Table.from_batches([batch])])
        taken, self._rest = self._rest.slice(0, rows), self._rest.slice(rows)
        return taken

    def matches(self, path: Path | None, rows: int) -> bool:
        """다음 `rows` 줄이 `path` 의 모든 줄과 같은지. 어느 쪽이든 그만큼 나아감."""
        same, left = path is not None and row_count(path) == rows, rows
        if same:
            for batch in _batches(path):
                same &= self.take(batch.num_rows).equals(pa.Table.from_batches([batch]))
            return same
        while left > 0:
            self.take(step := min(left, BATCH_ROWS))
            left -= step
        return False


def same_pieces(joined: Path, pieces: Sequence[tuple[Path | None, int]]) -> list[bool]:
    """이은 파일을 처음부터 읽어, 조각(파일, 줄 수)마다 그 자리의 줄이 파일과 같은지. 없는 파일은 False. 조각에 없는 줄이 있거나 모자라면 RowsDiffer."""
    with _unread_is_value_error(), _opened(joined) as file:
        reader = _Reader(file)
        same = [reader.matches(path, rows) for path, rows in pieces]
        if file.metadata.num_rows != sum(rows for _, rows in pieces):
            raise RowsDiffer("이은 파일의 줄 수가 조각들의 합과 다름")
        return same
