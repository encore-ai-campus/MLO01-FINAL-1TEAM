"""문서 하나의 이력(apps/rag_stream/history.sql). SQLite 로 실제 파일을 돌림: Flink 에만 있는 함수 둘은 같은 뜻으로 넣음. 실제 Flink 는 tests/streaming."""
import json
import sqlite3
from pathlib import Path

SQL = (Path(__file__).parents[2] / "apps" / "rag_stream" / "history.sql").read_text(encoding="utf-8").replace("${DOC_ID}", "D-1")
COLUMNS = ("occurred_at", "committed_at", "pk", "op", "lsn", "doc_id", "version_id", "trace_id", "after", "source_table")
BASE = {"version_id": "v1", "doc_version": "v1.0", "content_hash": "h1", "pii_purged_at": None, "chunk_archive_sha256": None}


def version(lsn, status, op="u", **changed):
    return row(lsn, op, "document_version", "v1", BASE | {"version_status": status} | changed)


def row(lsn, op, table, pk, after):
    return (f"2026-12-27 09:{lsn:02}:00", f"2026-12-27 10:{lsn:02}:00", pk, op, lsn, "D-1", "v1", None, json.dumps(after), table)


def history(*rows) -> list[tuple[str, str]]:
    db = sqlite3.connect(":memory:")
    db.create_function("JSON_VALUE", 2, lambda text, path: json.loads(text).get(path.removeprefix("$.")))
    db.create_function("DATE_FORMAT", 2, lambda at, _: at)
    db.execute(f"CREATE TABLE events ({', '.join(f'`{name}`' for name in COLUMNS)})")
    db.executemany(f"INSERT INTO events VALUES ({', '.join('?' * len(COLUMNS))})", rows)
    return [(at[11:16], what) for at, what, *_ in db.execute(SQL)]


def test_removing_a_leaver_from_the_text_is_not_a_new_publication():
    assert history(version(1, "active", "c"), version(2, "active", content_hash="h2", pii_purged_at="2026-12-27T00:00:00Z")) == [("09:01", "active")]


def test_pinning_the_archive_does_not_retire_the_version_again():
    assert history(version(1, "active", "c"), version(2, "archived"), version(3, "archived", chunk_archive_sha256="s")) == [
        ("09:01", "active"), ("09:02", "archived")]


def test_a_rollback_shows_every_turn():
    assert history(version(1, "active", "c"), version(2, "archived"), version(3, "archived", chunk_archive_sha256="s"), version(4, "active", chunk_archive_sha256="s")) == [
        ("09:01", "active"), ("09:02", "archived"), ("09:04", "active")]


def test_the_snapshot_read_again():
    """상태가 그대로면 다른 칸이 달라졌어도 내지 않고, 달라졌으면 스냅샷을 읽은 때로."""
    first = version(1, "active", "c")
    assert history(first, first, version(5, "active", "r", content_hash="h2")) == [("09:01", "active")]
    assert history(first, version(5, "active", "r", content_hash="h2"), version(6, "archived", "r", content_hash="h2")) == [("09:01", "active"), ("10:06", "archived")]


def test_other_tables_still_compare_the_whole_row():
    job = {"job_type": "ingest", "outcome": "failed", "result_code": "TEMP:X"}
    rows = [row(1, "c", "pipeline_job_result", "j1", job), row(2, "u", "pipeline_job_result", "j1", job), row(3, "u", "pipeline_job_result", "j1", job | {"result_code": "TEMP:Y"})]
    assert history(*rows) == [("09:01", "finished"), ("09:03", "finished")]
