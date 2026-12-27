"""문서 이력 레이크 합치기: 어디서 끊겨도 잃는 줄이 없고, 다시 부르면 이어지며, 읽은 파일만 지움. 저장소는 실제 폴더."""
import asyncio
import json
import logging
import os
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from storage_fakes import prepare_folder

from rag_pipeline import parquet_file
from rag_pipeline.jobs import Tally, lake_compaction
from rag_pipeline.jobs.lake_compaction import MERGED, compact_folder, needs_work
from rag_pipeline.parquet_file import stored_shape
from rag_pipeline.storage import FolderStorage, LineageLake, StorageAccessError

TODAY = date(2026, 12, 27)
DAY = "events/source_table=document_version/event_date=2026-12-20"
# 스트리밍이 쓰는 꼴: 시각은 INT96 이고 시간대가 없음
SCHEMA = pa.schema([("occurred_at", pa.timestamp("ns")), ("pk", pa.string()), ("lsn", pa.int64()), ("after", pa.string())])


class Killed(BaseException):
    """프로세스가 죽은 것처럼: 어느 except 도 잡지 않음."""


@pytest.fixture
def lake(tmp_path):
    return LineageLake(FolderStorage(prepare_folder(tmp_path / "lake", "lineage"), "lineage", versioned=False))


def small(lake, name, *lsns, day=DAY, schema=SCHEMA) -> Path:
    path = lake.storage.root / day / name
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"occurred_at": datetime(2026, 12, 20, 23, 59, 59, 999000), "pk": f"v{n}", "lsn": n, "after": None if n % 5 == 0 else '{"가": "나\\n"}'} for n in lsns]
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path, use_deprecated_int96_timestamps=True)
    return path


def names(lake, day=DAY) -> list[str]:
    return sorted(p.name for p in (lake.storage.root / day).iterdir())


def rows(lake, day=DAY) -> Counter:
    """조회가 읽는 파일의 모든 줄."""
    files = [p for p in (lake.storage.root / day).iterdir() if not p.name.startswith((".", "_"))]
    return Counter(tuple(row.items()) for p in files for row in pq.ParquetFile(p).read().to_pylist())


def run(lake, closed=lambda: False) -> Tally:
    tally = Tally()
    asyncio.run(lake_compaction._compact_all(SimpleNamespace(is_closed=closed), lake, TODAY, tally))
    return tally


def test_a_day_becomes_one_file_with_the_same_rows_and_types(lake):
    shape = stored_shape(small(lake, "part-a", 1, 2, 3))
    small(lake, "part-b", 5)
    small(lake, "part-c")  # 줄이 없는 파일
    before = rows(lake)
    assert run(lake) == Tally(done=1)
    [merged] = names(lake)
    path = lake.storage.root / DAY / merged
    assert merged.startswith(MERGED) and rows(lake) == before and stored_shape(path) == shape and shape[0][1] == "INT96"
    assert pq.ParquetFile(path).metadata.num_row_groups == 1
    assert os.stat(path).st_mode & 0o040  # 같은 그룹인 Flink 가 읽음
    assert run(lake) == Tally() and names(lake) == [merged]


def test_what_is_left_alone(lake):
    """파일 하나뿐 · 빈 폴더 · 오늘 · 답변 기록 · 쓰는 중인 파일 · 꼴이 다른 자리."""
    others = {"events/source_table=auth_audit_log/event_date=2026-12-20": ["part-a"],
              "events/source_table=document_version/event_date=2026-12-27": ["part-a", "part-b"],
              "events/source_table=answer_run/event_date=2026-12-20": ["part-a", "part-b"],
              "events/source_table=document_version/event_date=__HIVE_DEFAULT_PARTITION__": ["part-a", "part-b"],
              "events/source_table=document_version/event_date=2026-12-20/deeper": ["part-a", "part-b"],
              "other/event_date=2026-12-20": ["part-a", "part-b"]}
    for day, files in others.items():
        for name in files:
            small(lake, name, 1, day=day)
    (lake.storage.root / "events/source_table=document_version/event_date=2026-12-19").mkdir()
    for name in (".uncompacted-part-x", "..uncompacted-part-y.inprogress.1", "_SUCCESS"):
        (lake.storage.root / DAY / name).write_bytes(b"half")
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    assert run(lake) == Tally(done=1)
    assert [n for n in names(lake) if not n.startswith(MERGED)] == ["..uncompacted-part-y.inprogress.1", ".uncompacted-part-x", "_SUCCESS", "deeper"]
    assert all(names(lake, day) == files for day, files in others.items())


def stop_at(monkeypatch, method: str, call: int, *, after: bool):
    """저장소의 `method` 를 `call` 번째로 부를 때, 하기 앞이나 한 뒤에 죽음."""
    real, seen = getattr(FolderStorage, method), []

    def dying(self, *args, **options):
        seen.append(1)
        if len(seen) == call and not after:
            raise Killed
        result = real(self, *args, **options)
        if len(seen) == call:
            raise Killed
        return result
    monkeypatch.setattr(FolderStorage, method, dying)


@pytest.mark.parametrize("again", [False, True])  # 앞서 합친 파일이 있는 날에도
@pytest.mark.parametrize("method, call, after", [("download", 1, False), ("download", 2, True), ("put", 1, False), ("put", 1, True), ("download", 4, True),
                                                 ("delete", 1, False), ("delete", 1, True), ("_deletable", 1, False), ("_deletable", 2, False), ("_deletable", 3, False)])
def test_killed_anywhere_loses_nothing_and_the_next_run_finishes(lake, monkeypatch, method, call, after, again):
    if again:
        small(lake, "part-0", 10), small(lake, "part-1", 11, 12)
        run(lake)
    small(lake, "part-a", 1, 2), small(lake, "part-b", 3), small(lake, "part-c", 5)
    before = rows(lake)
    with monkeypatch.context() as m:
        stop_at(m, method, call, after=after)
        with pytest.raises(Killed):
            run(lake)
    assert set(rows(lake)) == set(before), "끊긴 동안에도 모든 줄이 있음"
    written = [n for n in names(lake) if n.startswith(MERGED)]
    assert run(lake).failed == 0
    assert rows(lake) == before and len(names(lake)) == 1
    if method != "download" and (method != "put" or after):
        assert names(lake)[0] in written, "이미 올린 파일을 다시 만들지 않음"
    assert run(lake) == Tally()


def test_files_that_appear_while_merging_stay(lake, monkeypatch):
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    real = FolderStorage.put

    def put(self, *args, **options):
        small(lake, "part-new", 9)
        return real(self, *args, **options)
    monkeypatch.setattr(FolderStorage, "put", put)
    assert run(lake) == Tally(done=1)
    assert len(names(lake)) == 2 and "part-new" in names(lake) and sum(rows(lake).values()) == 3


def test_the_same_rows_written_again_are_kept_and_merged_again(lake):
    """옛 체크포인트에서 이어 띄우면 같은 줄이 새 이름으로, 또는 지운 이름으로 다시 옴. 읽는 쪽이 한 번만 세므로 줄은 버리지 않음."""
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    run(lake)
    [first] = names(lake)
    small(lake, "part-a", 1), small(lake, "part-b", 2), small(lake, "part-c", 2, 3)
    before = rows(lake)
    assert run(lake).failed == 0
    [second] = names(lake)
    assert second != first and set(rows(lake)) == set(before)


def test_a_file_with_the_same_name_but_other_rows_is_not_deleted(lake, monkeypatch):
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    with monkeypatch.context() as m:
        stop_at(m, "delete", 1, after=False)
        with pytest.raises(Killed):
            run(lake)
    old = os.stat(small(lake, "part-a", 7)).st_mtime - 3600
    os.utime(lake.storage.root / DAY / "part-a", (old, old))
    run(lake)
    assert {dict(row)["lsn"] for row in rows(lake)} == {1, 2, 7} and len(names(lake)) == 1


def test_only_files_of_one_schema_are_joined(lake):
    wider = SCHEMA.append(pa.field("trace_id", pa.string()))
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    small(lake, "part-c", 3, schema=wider), small(lake, "part-d", 4, schema=wider)
    before = rows(lake)
    assert run(lake) == Tally(done=1)
    assert rows(lake) == before and len(names(lake)) == 2 and all(n.startswith(MERGED) for n in names(lake))
    assert run(lake) == Tally()


def test_a_broken_file_stops_only_its_own_folder(lake, caplog):
    other = DAY.replace("12-20", "12-21")
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    small(lake, "part-a", 1, day=other), small(lake, "part-b", 2, day=other)
    (lake.storage.root / DAY / "part-b").write_bytes(b"PAR1 broken PAR1")
    assert run(lake) == Tally(done=1, failed=1)
    assert names(lake) == ["part-a", "part-b"] and len(names(lake, other)) == 1
    assert "document_version 2026-12-20 에 깨진 파일이 있어(꼴이 다른 이름 1개)" in caplog.text and "part-" not in caplog.text


def test_a_wrong_result_is_taken_back_and_nothing_is_deleted(lake, monkeypatch):
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    real = lake_compaction.join_files

    def wrong(paths, to, metadata):
        real([paths[0], paths[0]], to, metadata)  # 줄 수는 같고 내용이 다름
    monkeypatch.setattr(lake_compaction, "join_files", wrong)
    assert run(lake) == Tally(failed=1) and names(lake) == ["part-a", "part-b"]


def test_new_files_beside_a_merged_one(lake):
    """새 파일 하나로는 합친 파일을 다시 쓰지 않음."""
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    run(lake)
    [merged] = names(lake)
    late = small(lake, "part-c", 3)
    os.utime(late, (late.stat().st_mtime + 10,) * 2)
    [folder] = lake.history_before(TODAY)
    assert not needs_work(folder.files) and names(lake) == sorted([merged, "part-c"])
    small(lake, "part-d", 4)
    assert run(lake) == Tally(done=1) and len(names(lake)) == 1 and sum(rows(lake).values()) == 4


def test_a_file_gone_after_the_listing_is_skipped(lake):
    small(lake, "part-a", 1), small(lake, "part-b", 2), small(lake, "part-c", 3)
    [folder] = lake.history_before(TODAY)
    (lake.storage.root / DAY / "part-b").unlink()
    assert compact_folder(lake, folder).removed == 2 and sum(rows(lake).values()) == 2


def test_the_rest_waits_for_the_next_night(lake, monkeypatch, caplog):
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    monkeypatch.setattr(lake_compaction, "WORK_S", -1.0)
    assert run(lake) == Tally() and len(names(lake)) == 2 and "폴더 1개" in caplog.text


def test_more_rows_than_one_batch(lake, monkeypatch):
    monkeypatch.setattr("rag_pipeline.parquet_file.BATCH_ROWS", 4)
    small(lake, "part-a", *range(1, 11)), small(lake, "part-b", *range(20, 23)), small(lake, "part-c", *range(30, 39))
    before = rows(lake)
    assert run(lake) == Tally(done=1) and rows(lake) == before


def test_the_merged_file_says_what_it_holds(lake):
    small(lake, "part-a", 1), small(lake, "part-b", 2, 3)
    run(lake)
    kept = pq.ParquetFile(lake.storage.root / DAY / names(lake)[0]).metadata.metadata[b"pieces"]
    assert json.loads(kept) == [["part-a", 1], ["part-b", 2]]


@pytest.mark.parametrize("error", [pa.ArrowMemoryError("malloc failed"), OSError(5, "I/O error"), pa.ArrowInvalid("broken")])
def test_a_merged_file_it_could_not_read_back_is_not_taken_back(lake, monkeypatch, error):
    """올린 뒤 겹쳐 돈 다른 실행이 확인하고 옛 파일을 지움. 이 실행만 되읽지 못했다고 거두면 줄이 모두 사라짐."""
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    before = rows(lake)
    put = FolderStorage.put

    def put_then_other(self, *args, **options):
        monkeypatch.setattr(FolderStorage, "put", put)
        made = put(self, *args, **options)
        [other] = lake.history_before(TODAY)
        assert compact_folder(lake, other).removed == 2

        def fails(self, path, rows):
            raise error
        monkeypatch.setattr(parquet_file._Reader, "matches", fails)
        return made
    monkeypatch.setattr(FolderStorage, "put", put_then_other)
    assert run(lake) == Tally(failed=1) and rows(lake) == before


def test_a_wrong_merged_file_stays_when_an_old_file_is_already_gone(lake, monkeypatch):
    small(lake, "part-a", 1), small(lake, "part-b", 2)

    def other_run_deleted(*args):
        (lake.storage.root / DAY / "part-a").unlink()
        return [False, False]
    monkeypatch.setattr(lake_compaction, "same_pieces", other_run_deleted)
    assert run(lake) == Tally(failed=1) and {dict(row)["lsn"] for row in rows(lake)} == {1, 2}


@pytest.mark.parametrize("where", ["footer", "rows"])
def test_the_broken_file_is_named(lake, caplog, where):
    good, bad = f"compacted-part-{uuid4()}-0-3", f"compacted-part-{uuid4()}-0-4"
    small(lake, good, 1), small(lake, bad, *range(200))
    path = lake.storage.root / DAY / bad
    body = path.read_bytes()
    path.write_bytes(body[:-20] if where == "footer" else body[:4] + b"\xff" * 300 + body[304:])
    assert run(lake) == Tally(failed=1) and names(lake) == sorted([good, bad])
    assert bad in caplog.text and good not in caplog.text
    path.rename(lake.storage.root / "moved-away")  # README 5절
    small(lake, f"part-{uuid4()}-task-0-file-1", 5)
    assert run(lake) == Tally(done=1)


@pytest.mark.parametrize("error", [pa.ArrowMemoryError("malloc failed"), OSError(28, "No space left")])
def test_no_file_is_called_broken_when_this_server_is_the_problem(lake, monkeypatch, caplog, error):
    small(lake, f"part-{uuid4()}-0-1", 1), small(lake, f"part-{uuid4()}-0-2", 2)

    def fails(*args, **options):
        raise error
    monkeypatch.setattr(pq.ParquetFile, "iter_batches", fails)
    assert run(lake) == Tally(failed=1) and "깨진" not in caplog.text and "part-" not in caplog.text


def test_only_names_without_room_for_a_document_or_a_person_are_logged():
    unique = "80cdb408-ec3a-4faf-bb08-bb57d6e94f73"
    ours = [f"part-{unique}-0-12", f"compacted-part-{unique}-0-12", f"part-{unique}-task-0-file-2", f"{MERGED}{'0a' * 16}.parquet"]
    assert all(map(lake_compaction.OUR_NAME.fullmatch, ours))
    others = ["IT-FIN-008.parquet", f"part-{unique}-IT-FIN-008", f"part-IT-FIN-008-{unique}", f"part-{unique}-0-12-kim", "merged-hong.parquet", f"part-{unique}-0-12\nIT-FIN-008"]
    assert str(lake_compaction.BrokenFiles([ours[0], *others])) == f"{ours[0]}, 꼴이 다른 이름 6개"


def test_a_late_file_is_joined_the_next_night_even_alone(lake):
    small(lake, "part-a", 1), small(lake, "part-b", 2)
    run(lake)
    late = small(lake, "part-late", 3)
    os.utime(late, (late.stat().st_mtime - 60,) * 2)
    assert run(lake) == Tally(done=1) and len(names(lake)) == 1 and sum(rows(lake).values()) == 3
    assert run(lake) == Tally()


def test_no_right_to_read_stops_at_the_first_folder(lake, monkeypatch, caplog):
    for day in ("12-18", "12-19", "12-20"):
        small(lake, "part-a", 1, day=DAY.replace("12-20", day)), small(lake, "part-b", 2, day=DAY.replace("12-20", day))

    def denied(*args):
        raise StorageAccessError("denied")
    monkeypatch.setattr(FolderStorage, "download", denied)
    assert run(lake) == Tally(failed=1) and len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_it_stops_when_the_db_connection_is_gone(lake):
    """같은 작업이 둘 돌지 않게 하는 잠금은 DB 연결에 걸려 있음."""
    other = DAY.replace("12-20", "12-19")
    for day in (other, DAY):
        small(lake, "part-a", 1, day=day), small(lake, "part-b", 2, day=day)
    states = iter([False, True])
    with pytest.raises(ConnectionError):
        run(lake, closed=lambda: next(states))
    assert len(names(lake, other)) == 1 and len(names(lake)) == 2
