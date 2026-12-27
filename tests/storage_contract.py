"""저장소의 공통 계약: 같은 시험을 `Storage` 의 모든 구현에 돌림. 새 저장소는 `Place` 하나를 더하고 이 파일의 시험을 import 해 돌림.

쓰는 법: 시험 파일에 `place` 픽스처를 두고 `from storage_contract import *`. 할 수 없는 일(`supports`)은 거절하는지를 봄.
"""
import hashlib
import multiprocessing
import os
import re
import signal
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import pytest
from storage_fakes import MemoryStorage

from rag_pipeline.storage import (
    ArchiveStore,
    FolderStorage,
    LawRawStore,
    LineageLake,
    OriginalStore,
    Removal,
    Storage,
    StorageAccessError,
    StorageContentError,
    StorageError,
    StorageNotFoundError,
    StorageRequestError,
    StorageTransientError,
    StoredVersion,
    UploadReservation,
    can_delete_own,
)

BIG = 48 * 1024 * 1024  # 쓰는 도중에 죽일 수 있을 만큼


@dataclass(frozen=True)
class Place:
    """시험할 자리 하나. `opener(*arguments)` 는 다른 프로세스에서도 부를 수 있는 모듈의 함수여야 함(메모리는 프로세스를 나누지 못함)."""

    opener: Callable[..., Storage]
    arguments: tuple = ()
    processes: bool = True
    mark_deleted: Callable[[Storage, str], str] | None = None  # 판을 지우지 않는 보통 삭제. 얹은 표시의 판 ID
    break_it: Callable[[Storage, str], None] | None = None  # (저장소, "access" | "request" | "transient"): 그 뒤의 읽기가 그 오류로 끝나게

    def open(self) -> Storage:
        return self.opener(*self.arguments)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def put(storage: Storage, key: str, data: bytes, **options) -> str | None:
    return storage.put(key, data, sha(data), media_type="application/octet-stream", **options)


def new_key(folder: str = "docs", ext: str = "md") -> str:
    return f"{folder}/{uuid.uuid4().hex}.{ext}"


def needs(storage: Storage, *features: str) -> None:
    if missing := [f for f in features if not storage.supports(f)]:
        pytest.skip(f"이 자리는 하지 않음: {missing}")


def test_every_version_stays_readable_and_newest_comes_first(place):
    storage, key = place.open(), new_key()
    needs(storage, "versions", "pins")
    ids = [put(storage, key, body, tag=f"tag-{n}") for n, body in enumerate((b"one", b"two", b"three"))]
    put(storage, key.replace(".md", "0.md"), b"other name")
    assert len(set(ids)) == 3 and [v.version_id for v in storage.versions(key)] == ids[::-1]
    assert [storage.read(key, i) for i in ids] == [b"one", b"two", b"three"] and storage.read(key) == b"three"
    assert (storage.find(key).version_id, storage.find(key, ids[0]).version_id, storage.find(key, ids[0]).size) == (ids[2], ids[0], 3)
    assert [storage.find(key, i).tag for i in ids] == ["tag-0", "tag-1", "tag-2"]
    times = [v.modified for v in storage.versions(key)]
    assert times == sorted(times, reverse=True) and all(t.tzinfo for t in times)


def test_notes_come_back_or_are_known_to_be_dropped(place):
    storage, key = place.open(), new_key()
    needs(storage, "versions")
    put(storage, key, b"x", tag="intake", notes={"uploaded_by": "someone"})
    assert storage.find(key).notes in ({"uploaded_by": "someone"}, None)


def test_create_once_never_replaces(place):
    storage, key = place.open(), new_key("content", "json")
    needs(storage, "create_once")
    first = put(storage, key, b"first", create_once=True)
    assert first and put(storage, key, b"first", create_once=True) is None and put(storage, key, b"second", create_once=True) is None
    assert storage.read(key) == b"first" and len(list(storage.versions(key))) == 1
    if storage.supports("pins"):
        assert storage.find(key).version_id == first and storage.read(key, first) == b"first"


def test_missing_is_missing(place):
    storage, key = place.open(), new_key()
    assert storage.find(key) is None and list(storage.versions(key)) == [] and list(storage.scan("nowhere/")) == []
    with pytest.raises(StorageNotFoundError):
        storage.read(key)
    put(storage, key, b"x")
    gone = str(uuid.uuid4())
    if storage.supports("pins"):
        assert storage.find(key, gone) is None
        with pytest.raises(StorageNotFoundError):
            storage.read(key, gone)


def test_wrong_checksum_stores_nothing(place):
    storage, key = place.open(), new_key()
    with pytest.raises(StorageRequestError) as caught:
        storage.put(key, b"body", sha(b"other"), media_type="text/plain")
    assert caught.value.definitive_put_failure and storage.find(key) is None


@pytest.mark.parametrize("kind, error", [("access", StorageAccessError), ("request", StorageRequestError), ("transient", StorageTransientError)])
def test_errors_come_in_four_kinds(place, kind, error):
    storage, key = place.open(), new_key()
    if place.break_it is None:
        pytest.skip("이 자리에서는 오류를 만들지 않음")
    put(storage, key, b"x")
    place.break_it(storage, kind)
    for look in (lambda: storage.read(key), lambda: storage.find(key)):
        with pytest.raises(StorageError) as caught:
            look()
        assert type(caught.value) is error and caught.value.kind == kind and caught.value.cause_name


def test_scan_sees_everything_under_a_folder_and_nothing_else(place):
    storage, top = place.open(), uuid.uuid4().hex
    names = {f"{top}/events/source_table=a/event_date=2026-12-01/part-0.parquet", f"{top}/events/source_table=a/event_date=2026-12-02/part-1.parquet",
             f"{top}/events/source_table=ab/part-0.parquet", f"{top}/root.json"}
    for name in names:
        put(storage, name, b"x", create_once=storage.supports("create_once"))
    assert {v.key for v in storage.scan(f"{top}/")} == names == {v.key for v in storage.scan() if v.key.startswith(top)}
    assert {v.key for v in storage.scan(f"{top}/events/source_table=a/")} == {n for n in names if "source_table=a/" in n}


def test_scan_keeps_versions_of_one_name_together(place):
    storage, top = place.open(), uuid.uuid4().hex
    needs(storage, "versions")
    ids = {name: [put(storage, f"{top}/{name}.md", bytes([n]), tag=f"{name}-{n}") for n in range(3)][::-1] for name in ("A-1", "A-10", "B.v2")}
    seen: dict[str, list[str]] = {}
    order = [seen.setdefault(v.key, []).append(v.version_id) or v.key for v in storage.scan(f"{top}/")]
    assert {key.removeprefix(f"{top}/").removesuffix(".md"): found for key, found in seen.items()} == ids
    assert [key for n, key in enumerate(order) if key != order[n - 1]] == list(seen)


def test_moved_versions_keep_their_id_time_and_order(place):
    """이관: 접수 원장의 판 ID 는 고칠 수 없으므로 어느 저장소로 옮겨도 그대로여야 함."""
    storage, key = place.open(), new_key()
    if not storage.supports("versions"):
        if isinstance(storage, FolderStorage):  # S3 는 묻지 않고 받음. 이관 도구가 먼저 봄
            with pytest.raises(StorageRequestError):
                storage.bring(StoredVersion(key, "v", 1, datetime(2026, 12, 1, tzinfo=timezone.utc)), b"x", sha(b"x"))
        pytest.skip("판이 쌓이지 않는 자리")
    old = [StoredVersion(key, version_id, 1, datetime(2026, 12, 1, 9, tzinfo=timezone.utc) + timedelta(microseconds=n))
           for n, version_id in enumerate(("v+1/a=", "0f8fad5b-d9cb-469f-a165-70867728950e", ".x@1"))]
    for n, version in enumerate(old):
        for _ in range(2):  # 끊긴 뒤 다시 해도 같음
            storage.bring(version, bytes([n]), sha(bytes([n])))
    assert [(v.version_id, v.modified) for v in storage.versions(key)] == [(v.version_id, v.modified) for v in old[::-1]]
    assert [storage.read(key, v.version_id) for v in old] == [b"\0", b"\1", b"\2"] and storage.find(key, old[0].version_id).modified == old[0].modified
    new = put(storage, key, b"new", tag="intake-new")
    assert [v.version_id for v in storage.versions(key)] == [new, *(v.version_id for v in old[::-1])] == [v.version_id for v in storage.scan("docs/") if v.key == key]
    storage.delete([storage.find(key, old[1].version_id)])
    assert [v.version_id for v in storage.versions(key)] == [new, old[2].version_id, old[0].version_id]


def test_deleted_is_gone_and_the_rest_stays(place):
    storage, key, other = place.open(), new_key(), new_key()
    put(storage, key, b"old"), put(storage, other, b"kept")
    if storage.supports("versions"):
        put(storage, key, b"new")
        new, old = storage.versions(key)
        storage.delete([old])
        assert [v.version_id for v in storage.versions(key)] == [new.version_id] and storage.read(key) == b"new"
        assert storage.find(key, old.version_id) is None
    storage.delete(list(storage.versions(key)))
    storage.delete([])
    assert storage.find(key) is None and storage.read(other) == b"kept"


def test_what_is_live_and_what_is_removed(place):
    """판 자체를 지우면 흔적 없이 사라지고, 지우지 않은 판은 그대로 있음."""
    storage, key, other = place.open(), new_key(), new_key()
    needs(storage, "versions", "pins")
    old, new = put(storage, key, b"old", tag="old"), put(storage, key, b"new", tag="new")
    kept = put(storage, other, b"kept", tag="kept")
    live = lambda: {(v.key, v.version_id) for v in storage.live() if v.key in (key, other)}  # noqa: E731
    assert live() == {(key, old), (key, new), (other, kept)}
    assert storage.removed(key, old) is storage.removed(key, new) is None
    assert storage.removed(key, "nowhere") == storage.removed(new_key(), old) == Removal(None)
    storage.delete([storage.find(key, new)])
    assert live() == {(key, old), (other, kept)} and storage.removed(key, new) == Removal(None) and storage.removed(key, old) is None


def test_a_delete_marker_removes_every_version_under_it(place):
    if place.mark_deleted is None:
        pytest.skip("삭제 표시를 남기지 않는 자리")
    storage, key, other = place.open(), new_key(), new_key()
    old, new = put(storage, key, b"old", tag="old"), put(storage, key, b"new", tag="new")
    kept = put(storage, other, b"kept", tag="kept")
    live = lambda: {(v.key, v.version_id) for v in storage.live() if v.key in (key, other)}  # noqa: E731
    marker = place.mark_deleted(storage, key)
    assert live() == {(other, kept)} and storage.removed(key, old) == storage.removed(key, new) == Removal(marker) and storage.removed(other, kept) is None
    again = place.mark_deleted(storage, key)  # 표시 위에 표시: 지금 덮은 것
    assert again != marker and storage.removed(key, new) == Removal(again)
    newest = put(storage, key, b"newest", tag="newest")  # 표시 위에 새 판: 셋 다 다시 살아 있음
    assert live() == {(key, old), (key, new), (key, newest), (other, kept)} and storage.removed(key, old) is None
    if isinstance(storage, MemoryStorage):  # 묻힌 옛 표시는 흉내 내지 않음
        return
    storage.delete([storage.find(key, newest)])  # 새 판을 영구 삭제하면 옛 표시가 맨 위: 새 판에게는 이 지움의 흔적이 아님
    assert storage.removed(key, newest) == Removal(None) and storage.removed(key, new) == Removal(again)


def test_a_moved_version_is_removed_on_its_own(place):
    """이관한 판은 S3 에서 저마다 다른 이름이라 하나만 지울 수 있음."""
    storage, key = place.open(), new_key()
    needs(storage, "versions", "pins")
    old = [StoredVersion(key, version_id, 1, datetime(2026, 12, 1, 9, tzinfo=timezone.utc) + timedelta(hours=n)) for n, version_id in enumerate(("a/1=", "b"))]
    for n, version in enumerate(old):
        storage.bring(version, bytes([n]), sha(bytes([n])))
    assert {v.version_id for v in storage.live() if v.key == key} == {"a/1=", "b"}
    if place.mark_deleted is not None and not isinstance(storage, MemoryStorage):
        found = storage.find(key, "a/1=")
        marker = place.mark_deleted(storage, found.place)
        assert storage.removed(key, "a/1=") == Removal(marker)
    else:
        storage.delete([storage.find(key, "a/1=")])
        assert storage.removed(key, "a/1=") == Removal(None)
    assert {v.version_id for v in storage.live() if v.key == key} == {"b"} and storage.removed(key, "b") is None


def test_deleting_twice_is_not_an_error(place):
    storage, key = place.open(), new_key()
    put(storage, key, b"x")
    version = storage.find(key)
    storage.delete([version])
    storage.delete([version])
    assert storage.find(key) is None and can_delete_own(storage) and can_delete_own(storage)


def test_lock_holds_or_is_refused(place):
    storage, key = place.open(), new_key("audit", "parquet")
    until = (datetime.now(timezone.utc) + timedelta(seconds=15)).replace(microsecond=0)
    if not storage.supports("lock"):  # 조용히 넘어가지 않음
        with pytest.raises(StorageRequestError) as caught:
            put(storage, key, b"x", lock_until=until)
        assert caught.value.definitive_put_failure and storage.find(key) is None
        return
    put(storage, key, b"x", lock_until=until)
    locked = storage.find(key)
    assert locked.locked_until == until
    with pytest.raises(StorageAccessError):
        storage.delete([locked])
    assert storage.read(key) == b"x"


def test_download_and_upload_by_path(place, tmp_path):
    storage, key = place.open(), new_key("audit", "parquet")
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(os.urandom(3_000_000))
    target.write_bytes(b"longer than nothing")
    target.chmod(0o644)
    version = storage.put(key, source, sha(source.read_bytes()), media_type="application/octet-stream")
    storage.download(key, version, target)
    assert target.read_bytes() == source.read_bytes() and target.stat().st_mode & 0o777 == 0o600


# --- 여러 프로세스 -------------------------------------------------------------------------------------------

def _race(place: Place, key: str, name: str, start, out) -> None:
    storage = place.open()
    start.wait()
    won = put(storage, key, name.encode() * 50_000, create_once=True) is not None
    versions = [put(storage, f"race/{key}", f"{name}-{n}".encode(), tag=f"{name}-{n}") for n in range(5)] if storage.supports("versions") else []
    out.put((name, won, versions))


def test_processes_writing_together(place):
    if not place.processes:
        pytest.skip("프로세스를 나누지 못하는 자리")
    storage, key, context = place.open(), new_key("content", "json"), multiprocessing.get_context("spawn")
    needs(storage, "create_once")
    start, out = context.Barrier(4), context.Queue()
    workers = [context.Process(target=_race, args=(place, key, f"w{n}", start, out)) for n in range(4)]
    for worker in workers:
        worker.start()
    results = [out.get(timeout=60) for _ in workers]
    for worker in workers:
        worker.join(10)
    winners = [name for name, won, _ in results if won]
    assert len(winners) == 1 and storage.read(key) == winners[0].encode() * 50_000 and len(list(storage.versions(key))) == 1
    if storage.supports("versions"):
        written = {v for _, _, versions in results for v in versions}
        assert len(written) == 20 and {v.version_id for v in storage.versions(f"race/{key}")} == written
        for _, _, mine in results:  # 한 프로세스가 차례로 쓴 것은 그 차례대로
            assert [v.version_id for v in storage.versions(f"race/{key}") if v.version_id in mine] == mine[::-1]


def _write_big(place: Place, key: str, ready) -> None:
    storage, body = place.open(), b"x" * BIG
    digest = sha(body)
    ready.set()
    storage.put(key, body, digest, media_type="application/octet-stream", create_once=True)


@pytest.mark.parametrize("after_s", [0.0, 0.01, 0.05])
def test_killed_while_writing_leaves_all_or_nothing(place, after_s):
    if not place.processes:
        pytest.skip("프로세스를 나누지 못하는 자리")
    storage, key, context = place.open(), new_key("content", "json"), multiprocessing.get_context("spawn")
    needs(storage, "create_once")
    ready = context.Event()
    worker = context.Process(target=_write_big, args=(place, key, ready))
    worker.start()
    assert ready.wait(60)
    time.sleep(after_s)
    os.kill(worker.pid, signal.SIGKILL)
    worker.join(10)
    found = storage.find(key)
    assert found is None or found.size == BIG
    if found is None:
        assert [v.key for v in storage.scan("content/") if v.key == key] == []
        assert put(storage, key, b"again", create_once=True) and storage.read(key) == b"again"


# --- 공간의 규칙은 저장소를 모름 --------------------------------------------------------------------------------

def test_original_rules(place):
    storage = place.open()
    needs(storage, "versions", "pins")
    store, doc = OriginalStore(storage), f"IT-FIN-{uuid.uuid4().hex[:8]}"
    store.check()
    refs = []
    for n in range(3):
        body = f"body {n}".encode()
        refs.append(store.put_version(doc, UploadReservation(f"intake-{n}", "actor", len(body), sha(body)), body, sha(body)))
    assert store.versions(doc) == [r.version_id for r in refs[::-1]] and store.read_version(refs[0], sha(b"body 0")) == b"body 0"
    assert store.find_reserved(doc, UploadReservation("intake-1", "actor", 6, sha(b"body 1"))) == refs[1]
    assert store.find_reserved(doc, UploadReservation("intake-9", "actor", 6, sha(b"body 1"))) is None
    for wrong in (UploadReservation("intake-1", "actor", 7, sha(b"body 1")), UploadReservation("intake-1", "actor", 6, sha(b"body 2"))):
        with pytest.raises(StorageContentError):
            store.find_reserved(doc, wrong)
    with pytest.raises(TimeoutError):
        store.find_reserved(doc, UploadReservation("intake-1", "actor", 6, sha(b"body 1")), deadline=0)
    with pytest.raises(StorageContentError):
        store.read_version(refs[0], sha(b"body 1"))
    assert store.has_version(doc, refs[2].version_id) and not store.has_version(doc, str(uuid.uuid4()))


def test_archive_rules(place):
    storage = place.open()
    needs(storage, "create_once", "pins")
    store, version = ArchiveStore(storage), uuid.uuid4()
    store.check()
    ref = store.put_once(version, b"{}", sha(b"{}"))
    assert store.matches_uri(version, ref.uri) and store.put_once(version, b"[]", sha(b"[]")) is None
    assert store.latest_ref(version) == ref and store.read_pinned(ref, sha(b"{}")) == b"{}"
    with pytest.raises(StorageContentError):
        store.read_pinned(ref, sha(b"[]"))
    with pytest.raises(StorageNotFoundError):
        store.latest_ref(uuid.uuid4())


def test_law_and_lake_rules(place):
    storage = place.open()
    needs(storage, "create_once")
    law, key = LawRawStore(storage), f"law/{uuid.uuid4().hex}/1.json"
    assert law.put_once(key, b"1") == law.put_once(key, b"1") and law.put_once(key, b"2") is None and storage.read(key) == b"1"
    day = "events/source_table={}/event_date={}/part-{}.parquet"
    old, new, other = day.format("answer_run", "2020-01-01", 0), day.format("answer_run", "2020-01-03", 0), day.format("document_version", "2020-01-01", 0)
    for name in (old, new, other):
        put(storage, name, b"x", create_once=True)
    assert LineageLake(storage).delete_answer_runs_before(date(2020, 1, 2)) == 1
    assert [storage.find(n) is not None for n in (old, new, other)] == [False, True, True]


__all__ = [name for name in dir() if re.match(r"test_", name)]
