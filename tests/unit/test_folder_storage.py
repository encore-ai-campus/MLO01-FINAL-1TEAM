"""폴더 저장소만의 것(공통 계약은 `test_storage_everywhere.py`)과, 공간마다의 자리를 정하는 규칙."""
import errno
import logging
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from storage_contract import put, sha
from storage_fakes import prepare_folder

from rag_pipeline.config import Config
from rag_pipeline.storage import (
    ArchiveStore,
    FolderStorage,
    LineageLake,
    OriginalStore,
    S3Storage,
    StorageAccessError,
    StorageAddressError,
    StorageContentError,
    StorageNotFoundError,
    StorageRequestError,
    StorageTransientError,
    StoredVersion,
    UploadReservation,
    VersionRef,
    build_archive_store,
    build_law_raw_store,
    build_lineage_lake,
    build_original_store,
    storage_error_name,
)
from rag_pipeline.storage import folder as folder_module
from rag_pipeline.storage import folder_files

DOC = "IT-FIN-001.md"
HOUR = 3600


@pytest.fixture
def original(tmp_path) -> FolderStorage:
    return FolderStorage(prepare_folder(tmp_path / "original", "original"), "original", versioned=True)


@pytest.fixture
def archive(tmp_path) -> FolderStorage:
    return FolderStorage(prepare_folder(tmp_path / "archive", "archive"), "archive", versioned=False)


def _files(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


# --- 놓는 자리 -------------------------------------------------------------------------------------------------

def test_files_are_where_the_plan_says(original, archive):
    put(original, DOC, b"one", tag="intake-1")
    put(archive, "content/v-1.json", b"{}", create_once=True)
    assert _files(original.root) == {".rag-store", "IT-FIN-001/intake-1.md"} and _files(archive.root) == {".rag-store", "content/v-1.json"}
    assert (original.root / "IT-FIN-001/intake-1.md").stat().st_mode & 0o007 == 0


@pytest.mark.parametrize("version_id", ["3sL4kqtJlcpXroDTDmJ+rmSpXd3dIbrHY+MTRCxf3vjVBH40Nr8X8gdRQBpUMLUo", "a/b", "..", ".hidden", "~abc", "a~b", "100%", "가", "x.md", "a%2Fb"])
def test_version_ids_from_s3_come_back_unchanged(original, version_id):
    put(original, DOC, b"moved", tag=version_id)
    assert [v.version_id for v in original.versions(DOC)] == [version_id] == [v.version_id for v in original.scan()]
    assert original.read(DOC, version_id) == b"moved" and all(p.parent == original.root / "IT-FIN-001" for p in original.root.rglob("*.md"))


def test_order_is_the_servers_time_then_the_name(original):
    for name in ("b", "a", "c"):
        put(original, DOC, name.encode(), tag=name)
    os.utime(original.root / "IT-FIN-001/a.md", ns=(5_000_000_001, 5_000_000_001))
    os.utime(original.root / "IT-FIN-001/b.md", ns=(5_000_000_002, 5_000_000_002))  # 마이크로초보다 잘게 다름
    os.utime(original.root / "IT-FIN-001/c.md", ns=(5_000_000_002, 5_000_000_002))
    assert OriginalStore(original).versions("IT-FIN-001") == ["c", "b", "a"]


def test_a_clock_that_went_back_does_not_reorder(original):
    """파일 서버의 시계가 뒤로 가도 나중에 올린 판이 새 판. 아니면 그 업로드가 `SKIP:SUPERSEDED` 로 건너뛰어짐."""
    put(original, DOC, b"one", tag="first")
    ahead = original.root / "IT-FIN-001/first.md"
    os.utime(ahead, ns=(ahead.stat().st_mtime_ns + 600 * 10**9,) * 2)
    for name in ("second", "third"):
        put(original, DOC, name.encode(), tag=name)
    assert OriginalStore(original).versions("IT-FIN-001") == ["third", "second", "first"]
    times = [v.modified for v in original.versions(DOC)]
    assert times[0] > times[1] > times[2]


def test_links_inside_the_store_are_refused(original, archive, tmp_path):
    """뿌리는 링크여도 되고, 그 안의 링크는 따라가지 않음."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "v.md").write_bytes(b"secret")
    (original.root / "IT-FIN-002").symlink_to(outside)
    (original.root / "batch").symlink_to(outside)
    (original.root / "IT-FIN-003").mkdir()
    (original.root / "IT-FIN-003/v.md").symlink_to(outside / "v.md")
    version = StoredVersion("IT-FIN-002.md", "v", 6, datetime.now(timezone.utc))
    for call in (lambda: original.read("IT-FIN-002.md", "v"), lambda: original.find("IT-FIN-003.md", "v"), lambda: list(original.versions("IT-FIN-002.md")),
                 lambda: list(original.versions("IT-FIN-003.md")), lambda: put(original, "IT-FIN-002.md", b"new", tag="w"), lambda: put(original, "batch/a.md", b"new", tag="w"),
                 lambda: original.delete([version]), lambda: list(original.scan())):
        with pytest.raises(StorageRequestError) as caught:
            call()
        assert storage_error_name(caught.value) == "ELOOP"
    assert _files(outside) == {"v.md"} and [p.name for p in outside.iterdir()] == ["v.md"]
    (tmp_path / "link").symlink_to(archive.root)
    linked = FolderStorage(tmp_path / "link", "archive", versioned=False)
    linked.check()
    assert put(linked, "content/a.json", b"{}", create_once=True) and archive.read("content/a.json") == b"{}"


def test_what_a_nas_adds_is_not_a_version(original, archive):
    put(original, DOC, b"one", tag="i")
    put(archive, "content/v-1.json", b"{}", create_once=True)
    for root, folder in ((original.root, "IT-FIN-001"), (archive.root, "content")):
        for name in ("@eaDir/thumb.jpg", "#recycle/old.md", "desktop.ini", "Thumbs.db", "~$lock.md", f"{folder}/@eaDir/i.md@SynoEAStream", f"{folder}/desktop.ini", f"{folder}/Thumbs.db"):
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_bytes(b"x")
    (original.root / "notes.txt").write_bytes(b"x")  # 판은 이름마다의 폴더 안에만 있음
    assert [(v.key, v.version_id) for v in original.scan()] == [(DOC, "i")] == [(v.key, v.version_id) for v in original.versions(DOC)]
    assert [v.key for v in archive.scan()] == ["content/v-1.json"] == [v.key for v in archive.scan(with_leftovers=True)]


@pytest.mark.parametrize("key", ["", "/etc/passwd", "../x.md", "a/../b.md", "a//b.md", ".staging/x.md", "a/.x.md", "a\0.md"])
def test_names_cannot_leave_the_folder(original, archive, key):
    for storage in (original, archive):
        for call in (lambda: put(storage, key, b"x"), lambda: storage.find(key), lambda: list(storage.versions(key))):
            with pytest.raises(StorageRequestError):
                call()


def test_same_reservation_written_twice(original):
    store, twice = OriginalStore(original), UploadReservation("intake-1", "actor", 3, sha(b"one"))
    first = store.put_version("IT-FIN-001", twice, b"one", sha(b"one"))
    assert store.put_version("IT-FIN-001", twice, b"one", sha(b"one")) == first and store.versions("IT-FIN-001") == ["intake-1"]
    with pytest.raises(StorageRequestError) as caught:
        store.put_version("IT-FIN-001", twice, b"two", sha(b"two"))
    assert not caught.value.definitive_put_failure and store.read_version(first, sha(b"one")) == b"one"


def test_changed_content_is_noticed(original, archive):
    ref = OriginalStore(original).put_version("IT-FIN-001", UploadReservation("i", "a"), b"one", sha(b"one"))
    pin = ArchiveStore(archive).put_once("v-1", b"{}", sha(b"{}"))
    (original.root / "IT-FIN-001/i.md").write_bytes(b"other")
    (archive.root / "content/v-1.json").write_bytes(b"[]")
    with pytest.raises(StorageContentError):
        OriginalStore(original).read_version(ref, sha(b"one"))
    with pytest.raises(StorageContentError):  # 없어진 것과 다름(저장소 독립 계획 2.1)
        ArchiveStore(archive).read_pinned(pin, sha(b"{}"))


# --- 마운트가 풀림 · 멈춤 ------------------------------------------------------------------------------------------

def test_unmounted_folder_never_says_missing_or_empty(original, archive):
    put(original, DOC, b"one", tag="i")
    put(archive, "content/v-1.json", b"{}", create_once=True)
    for storage in (original, archive):
        (storage.root / ".rag-store").rename(storage.root / "gone")
    key = "content/v-1.json"
    calls = [lambda: original.read(DOC, "none"), lambda: original.find("IT-FIN-002.md"), lambda: list(original.versions("IT-FIN-002.md")),
             lambda: list(original.scan()), lambda: put(original, DOC, b"two"), lambda: archive.find("content/v-2.json"),
             lambda: put(archive, "content/v-3.json", b"x", create_once=True), lambda: archive.delete([]), original.check]
    for call in calls:
        with pytest.raises(StorageTransientError) as caught:
            call()
        assert storage_error_name(caught.value) == "StoreNotMounted"
    assert archive.read(key) == b"{}" and _files(original.root) == {"gone", "IT-FIN-001/i.md"}


def test_a_write_that_took_too_long_is_not_placed(tmp_path, monkeypatch):
    storage = FolderStorage(prepare_folder(tmp_path / "o", "original"), "original", versioned=True, put_limit_s=170)
    now = [1000.0]
    monkeypatch.setattr(folder_module, "monotonic", lambda: now[0])
    real = os.fsync

    def frozen(handle):  # 파일 서버가 10분 멈췄다 이어짐
        now[0] += 600
        real(handle)
    monkeypatch.setattr(os, "fsync", frozen)
    with pytest.raises(StorageTransientError) as caught:
        put(storage, DOC, b"late", tag="i")
    assert caught.value.definitive_put_failure and storage_error_name(caught.value) == "PutTooLate" and _files(storage.root) == {".rag-store"}


def test_lost_reply_of_a_link_is_not_a_conflict(original, archive, monkeypatch):
    real = os.link

    def link(source, target, **options):  # NFS: 됐는데 답을 잃어 다시 보내면 "이미 있음"
        real(source, target, **options)
        raise FileExistsError(errno.EEXIST, "File exists")
    monkeypatch.setattr(os, "link", link)
    assert put(original, DOC, b"one", tag="i") == "i" and put(archive, "content/a.json", b"{}", create_once=True) == sha(b"{}")


@pytest.mark.parametrize("code, error, definitive", [
    (errno.ENOSPC, StorageTransientError, True), (errno.ESTALE, StorageTransientError, True), (errno.EIO, StorageTransientError, True),
    (errno.EACCES, StorageAccessError, True), (errno.EROFS, StorageAccessError, True), (errno.ENAMETOOLONG, StorageRequestError, True)])
def test_failed_before_placing_is_a_sure_failure(original, monkeypatch, code, error, definitive):
    def fail(_):
        raise OSError(code, os.strerror(code))
    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(error) as caught:
        put(original, DOC, b"x", tag="i")
    assert caught.value.definitive_put_failure is definitive and storage_error_name(caught.value) == errno.errorcode[code]
    assert _files(original.root) == {".rag-store"}


def test_failed_while_placing_is_unknown(original, monkeypatch):
    def fail(*_):
        raise OSError(errno.EIO, "I/O error")
    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(StorageTransientError) as caught:
        put(original, DOC, b"x", tag="i")
    assert not caught.value.definitive_put_failure


def test_listed_but_not_found_is_a_late_cache_not_missing(original, archive, monkeypatch):
    """NFS · SMB: 다른 서버가 방금 쓴 것을 이 서버가 아직 없는 것으로 기억함. "없음"으로 답하면 작업이 영구 실패로 끝남."""
    put(original, DOC, b"one", tag="i")
    put(archive, "content/v-1.json", b"{}", create_once=True)
    real, late = folder_files.look, {"i.md": 99, "v-1.json": 1}

    def remembered(path):  # 앞의 것은 끝내 안 보이고, 뒤의 것은 목록을 읽으면 보임
        if late.get(path.name, 0) > 0:
            late[path.name] -= 1
            return None
        return real(path)
    monkeypatch.setattr(folder_files, "look", remembered)
    for look in (lambda: original.find(DOC, "i"), lambda: original.read(DOC, "i")):
        with pytest.raises(StorageTransientError) as caught:
            look()
        assert storage_error_name(caught.value) == "ESTALE"
    assert archive.read("content/v-1.json") == b"{}" and original.find(DOC, "none") is None


# --- 시작할 때 -------------------------------------------------------------------------------------------------

def test_check_is_repeatable_and_leaves_one_file(original):
    original.check(), original.check()
    (original.root / ".rag-store").write_text("original\n시험 설치 · 담당이 바뀜\n", encoding="utf-8")  # 둘째 줄부터는 메모
    original.check()
    assert _files(original.root) == {".rag-store", ".rag-probe"} and list(original.scan()) == []


def test_check_refuses_what_cannot_be_a_store(tmp_path, monkeypatch):
    root = prepare_folder(tmp_path / "a", "archive")
    with pytest.raises(RuntimeError, match="첫 줄이 original"):
        FolderStorage(root, "original", versioned=True).check()
    storage = FolderStorage(root, "archive", versioned=False)
    (root / ".rag-probe").write_text("다른 설치")
    with pytest.raises(RuntimeError, match="내용이"):
        storage.check()

    def unsupported(*_):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")
    with monkeypatch.context() as patched, pytest.raises(RuntimeError, match="하드 링크를 만들 수 없습니다"):
        patched.setattr(os, "link", unsupported)
        storage.check()
    with monkeypatch.context() as patched, pytest.raises(RuntimeError, match="덮어씁니다"):
        patched.setattr(os, "link", lambda a, b: Path(b).write_bytes(Path(a).read_bytes()))
        storage.check()
    (root / ".staging").rmdir()
    with pytest.raises(StorageNotFoundError):
        storage.check()


def test_half_written_files_are_ignored_and_swept_after_an_hour(archive):
    staging = archive.root / ".staging"
    for name, age in ((".tmp-old", 2 * HOUR), (".tmp-young", HOUR / 2), ("not-ours", 9 * HOUR)):
        (staging / name).write_bytes(b"half")
        at = datetime.now().timestamp() - age
        os.utime(staging / name, (at, at))
    assert list(archive.scan(with_leftovers=True)) == []
    put(archive, "content/a.json", b"{}", create_once=True)
    assert {p.name for p in staging.iterdir()} == {".tmp-young", "not-ours"}


# --- 문서 이력 -------------------------------------------------------------------------------------------------

def _lake(root: Path, name: str, days_old: float) -> Path:
    path = root / "events/source_table=answer_run" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    at = (datetime.now(timezone.utc) - timedelta(days=days_old)).timestamp()
    os.utime(path, (at, at))
    return path


def test_purge_leaves_files_that_may_still_be_written(tmp_path):
    root = prepare_folder(tmp_path / "lake", "lineage")
    lake = LineageLake(FolderStorage(root, "lineage", versioned=False))
    gone = [_lake(root, "event_date=2026-01-01/compacted-part-0.parquet", 0), _lake(root, "event_date=2026-01-01/..uncompacted-part-1.inprogress.9", 8)]
    kept = [_lake(root, "event_date=2026-01-01/..uncompacted-part-2.inprogress.9", 6),  # 지난 날짜의 줄을 지금 쓰는 중일 수 있음
            _lake(root, "event_date=2026-01-02/compacted-part-0.parquet", 90), _lake(root, "event_date=2026-01-02/..part-3.inprogress.1", 90)]
    assert lake.delete_answer_runs_before(date(2026, 1, 2)) == 2
    assert not any(p.exists() for p in gone) and all(p.exists() for p in kept)


@pytest.mark.skipif(os.geteuid() == 0, reason="root 는 권한을 보지 않음")
def test_purge_says_at_once_when_it_will_not_be_able_to_delete(tmp_path):
    root = prepare_folder(tmp_path / "lake", "lineage")
    day = _lake(root, "event_date=2026-01-05/compacted-part-0.parquet", 0).parent
    day.chmod(0o550)  # 다른 계정(Flink)이 만들고 그룹에 쓰기를 주지 않은 폴더
    try:
        with pytest.raises(StorageAccessError):
            LineageLake(FolderStorage(root, "lineage", versioned=False)).delete_answer_runs_before(date(2026, 1, 1))
    finally:
        day.chmod(0o750)


# --- 공간마다의 자리 ---------------------------------------------------------------------------------------------

def _cfg(**places) -> Config:
    return Config("postgresql://unused", **places)


def test_each_space_picks_its_own_kind(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    cfg = _cfg(original_store=f"file://{tmp_path}/original", chunk_archive_bucket="archive", law_raw_store="s3://law", lineage_lake_url=f"file://{tmp_path}/lake")
    kinds = [type(build(cfg).storage) for build in (build_original_store, build_archive_store, build_law_raw_store, build_lineage_lake)]
    assert kinds == [FolderStorage, S3Storage, S3Storage, FolderStorage]
    original = build_original_store(cfg).storage
    assert (original.space, original.versioned, original.put_limit_s) == ("original", True, 170) and not build_lineage_lake(cfg).storage.versioned
    assert [build(_cfg(raw_bucket="raw")) for build in (build_archive_store, build_law_raw_store, build_lineage_lake)] == [None] * 3


@pytest.mark.parametrize("places, message", [
    ({}, "ORIGINAL_STORE"),
    ({"raw_bucket": "raw", "original_store": "s3://raw"}, "하나만"),
    ({"raw_bucket": "raw", "chunk_archive_bucket": "raw"}, "겹칩니다"),
    ({"raw_bucket": "raw", "law_raw_store": "s3://raw"}, "겹칩니다"),
    ({"original_store": "file:///mnt/rag", "chunk_archive_store": "file:///mnt/rag/archive"}, "겹칩니다"),
    ({"original_store": "file:///mnt/rag/a/../b", "lineage_lake_url": "file:///mnt/rag/b/"}, "겹칩니다"),
    ({"original_store": "file:///"}, "ORIGINAL_STORE"),
    ({"original_store": "file://mnt/rag"}, "ORIGINAL_STORE"),
    ({"original_store": "file:///mnt/a%20b"}, "ORIGINAL_STORE"),
    ({"original_store": "/mnt/rag"}, "ORIGINAL_STORE"),
    ({"original_store": "s3://raw/prefix"}, "ORIGINAL_STORE"),
    ({"original_store": "smb://server/share"}, "ORIGINAL_STORE"),
])
def test_wrong_places_do_not_start(places, message):
    with pytest.raises(ValueError, match=message):
        _cfg(**places)


def test_neighbour_folders_are_fine_and_links_are_followed(tmp_path):
    _cfg(original_store="file:///mnt/rag/original", chunk_archive_store="file:///mnt/rag/original-old")
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(ValueError, match="겹칩니다"):
        _cfg(original_store=f"file://{tmp_path}/real", lineage_lake_url=f"file://{tmp_path}/link/lake")


def test_environment_names(monkeypatch, tmp_path):
    for name in ("RAW_BUCKET", "CHUNK_ARCHIVE_BUCKET", "LAW_RAW_BUCKET", "LINEAGE_LAKE_BUCKET"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"DATABASE_URL": "postgresql://unused", "ORIGINAL_STORE": "file:///mnt/o", "CHUNK_ARCHIVE_STORE": "s3://a", "LAW_RAW_STORE": "file:///mnt/l",
                        "LINEAGE_LAKE_URL": "s3://lake"}.items():
        monkeypatch.setenv(name, value)
    assert Config.from_env().store_urls == {"original": "file:///mnt/o", "archive": "s3://a", "law": "file:///mnt/l", "lineage": "s3://lake"}
    monkeypatch.setenv("RAW_BUCKET", "raw")
    with pytest.raises(ValueError, match="하나만"):
        Config.from_env()


def test_kms_key_is_not_silently_dropped(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        build_original_store(_cfg(original_store=f"file://{tmp_path}", kms_key_id="key"))
    assert [(r.event, r.key) for r in caplog.records] == [("storage.no_kms", "original")]


def test_addresses_of_the_old_bucket_are_not_this_folders(archive):
    store = ArchiveStore(archive)
    pin = store.put_once("v-1", b"{}", sha(b"{}"))
    assert store.matches_uri("v-1", pin.uri) and not store.matches_uri("v-1", "s3://archive/content/v-1.json")
    with pytest.raises(StorageAddressError):
        store.read_pinned(VersionRef("s3://archive/content/v-1.json", pin.version_id), sha(b"{}"))
