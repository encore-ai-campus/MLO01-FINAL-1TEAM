"""Parquet 모듈: 되읽은 줄이 쓴 줄과 같고, 하나라도 다르면 내용 해시가 다르며, 실패한 쓰기는 파일을 남기지 않음."""
import re
from hashlib import sha256
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from rag_pipeline import parquet_file
from rag_pipeline.parquet_file import (
    CONTENT_SHA256,
    ROWS,
    ContentCounter,
    ParquetWriter,
    count_content,
    read_metadata,
    read_rows,
)

COLUMNS = {"id": "int", "at": "time", "body": "text", "tags": "texts", "ok": "bool"}
SEOUL = timezone(timedelta(hours=9))
LINES = [
    {"id": 1, "at": datetime(2026, 1, 1, 8, 59, 59, 999999, SEOUL), "body": '{"가": "\\u0000 줄\\n바꿈"}', "tags": ["FIN", None], "ok": True},
    {"id": 2**62, "at": datetime(2025, 12, 31, 23, 59, 59, 1, UTC), "body": None, "tags": [], "ok": None},
    {"id": 3, "at": None, "body": "", "tags": None, "ok": False},
]


def write(path: Path, batches, columns=COLUMNS):
    with ParquetWriter(path, columns, {"표": "아무 표"}) as out:
        for rows in batches:
            out.write(rows)
    return out.content


def test_the_file_reads_back_as_written_however_it_was_split(tmp_path):
    whole = write(tmp_path / "a", [LINES])
    split = write(tmp_path / "b", [LINES[:1], [], LINES[1:]])
    assert whole == split == count_content(tmp_path / "a") == count_content(tmp_path / "b")
    assert whole.rows == 3
    assert [row for rows in read_rows(tmp_path / "b", 2) for row in rows] == LINES
    seoul = next(read_rows(tmp_path / "a"))[1]["at"]
    assert seoul.isoformat() == "2026-01-01T08:59:59.000001+09:00"
    assert read_metadata(tmp_path / "a") == {"표": "아무 표", ROWS: "3", CONTENT_SHA256: whole.sha256}


def test_no_rows_is_still_a_readable_file(tmp_path):
    assert write(tmp_path / "a", []) == count_content(tmp_path / "a") == ContentCounter().content


@pytest.mark.parametrize("change", [
    {"id": 4}, {"at": LINES[0]["at"] + timedelta(microseconds=1)}, {"body": ""}, {"tags": ["FIN"]}, {"tags": ["FIN", ""]}, {"ok": None}])
def test_any_changed_value_changes_the_hash(tmp_path, change):
    before = write(tmp_path / "a", [LINES])
    after = write(tmp_path / "b", [[LINES[0] | change, *LINES[1:]]])
    assert before.rows == after.rows and before.sha256 != after.sha256


def test_order_is_part_of_the_content(tmp_path):
    assert write(tmp_path / "a", [LINES]) != write(tmp_path / "b", [LINES[::-1]])


@pytest.mark.parametrize("bad", [
    {"at": datetime(2026, 1, 1)}, {"id": "글"}, {"body": b"\x00"}, {"new": 1}])
def test_a_value_it_cannot_keep_fails_and_leaves_no_file(tmp_path, bad):
    with pytest.raises((ValueError, TypeError)):  # pyarrow 의 ArrowInvalid 는 ValueError, ArrowTypeError 는 TypeError
        write(tmp_path / "a", [LINES, [LINES[0] | bad]])
    assert not (tmp_path / "a").exists()


def test_a_value_arrow_turns_into_another_is_caught_by_reading_back(tmp_path):
    """글 하나를 글의 목록 칸에 넣으면 Arrow 는 글자마다 나눔. 쓸 때는 지나가고 되읽은 해시가 다름."""
    assert write(tmp_path / "a", [[LINES[0] | {"tags": "FIN"}]]) != count_content(tmp_path / "a")


def test_a_missing_column_is_refused(tmp_path):
    with pytest.raises(ValueError):
        write(tmp_path / "a", [[{"id": 1}]])


def test_reading_back_holds_one_batch_and_not_the_file(tmp_path):
    def most(rows: int) -> int:
        with ParquetWriter(tmp_path / "a", {"body": "text"}, {}) as out:
            for start in range(0, rows, 10_000):
                out.write([{"body": sha256(str(i).encode()).hexdigest() * 4} for i in range(start, start + 10_000)])
        return max(parquet_file.pa.total_allocated_bytes() for _ in read_rows(tmp_path / "a"))
    assert most(120_000) < 1.5 * most(30_000)


def test_only_this_module_calls_pyarrow():
    apps = Path(__file__).parents[2] / "apps"
    calls = re.compile(r"^\s*(import|from) pyarrow", re.MULTILINE)
    assert [p.name for name in ("rag_pipeline", "rag_api", "rag_shared") for p in (apps / name).rglob("*.py")
            if calls.search(p.read_text(encoding="utf-8"))] == ["parquet_file.py"]


def test_bytes_come_back_as_they_were(tmp_path):
    rows = [{"id": "a", "raw": bytes(range(256))}, {"id": "b", "raw": b""}]
    with ParquetWriter(tmp_path / "a", {"id": "text", "raw": "bytes"}, {}) as out:
        out.write(rows)
    assert [row for part in read_rows(tmp_path / "a") for row in part] == rows
    assert count_content(tmp_path / "a") == out.content
