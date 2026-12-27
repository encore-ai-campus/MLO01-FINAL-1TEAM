"""원본의 판을 지우는 전용 열쇠(16차 171줄): 보통 열쇠로 대신하지 않고, 폴더에는 열쇠를 요구하지 않음."""
import hashlib

import boto3
import pytest

from rag_pipeline.config import Config
from rag_pipeline.convert.errors import NOTICES
from rag_pipeline.offboarding.places import UNREAD
from rag_pipeline.storage import ArchiveStore, OriginalStore, StorageAccessError, UploadReservation, build_original_remover, build_original_store
from rag_pipeline.storage import archive_key
from rag_pipeline.storage.folder import FolderStorage

KEY = {"original_purge_access_key_id": "purge-id", "original_purge_secret_access_key": "purge-secret"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def folder(tmp_path):
    def make(space):
        root = tmp_path / space
        (root / ".staging").mkdir(parents=True)
        (root / ".rag-store").write_text(space)
        return root
    return make


def test_s3_uses_only_the_key_made_for_deleting(monkeypatch):
    seen = []
    monkeypatch.setattr(boto3, "client", lambda name, **kwargs: seen.append(kwargs) or object())
    assert build_original_remover(Config("postgresql://unused/x", "raw")) is None and seen == []
    remover = build_original_remover(Config("postgresql://unused/x", "raw", **KEY))
    assert remover.bucket == "raw" and (seen[0]["aws_access_key_id"], seen[0]["aws_secret_access_key"]) == ("purge-id", "purge-secret")
    build_original_store(Config("postgresql://unused/x", "raw", **KEY))
    assert "aws_access_key_id" not in seen[1]  # 다른 일은 보통 열쇠로


def test_the_key_is_whole_is_not_the_ordinary_one_and_is_not_shown(monkeypatch):
    with pytest.raises(ValueError, match="함께"):
        Config("postgresql://unused/x", "raw", original_purge_access_key_id="purge-id")
    assert "purge-secret" not in repr(Config("postgresql://unused/x", "raw", **KEY))
    for name, value in {"DATABASE_URL": "postgresql://unused/x", "RAW_BUCKET": "raw", "AWS_ACCESS_KEY_ID": "same",
                        "ORIGINAL_PURGE_ACCESS_KEY_ID": "same", "ORIGINAL_PURGE_SECRET_ACCESS_KEY": "s"}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="보통 열쇠"):
        Config.from_env()
    monkeypatch.setenv("ORIGINAL_PURGE_ACCESS_KEY_ID", "other")
    assert Config.from_env().original_purge_key == ("other", "s")


def test_a_folder_needs_no_key_and_only_the_chosen_version_goes(folder):
    root = folder("original")
    cfg = Config("postgresql://unused/x", original_store=f"file://{root}")
    store = build_original_store(cfg)
    first, second = (store.put_version("HR-001", UploadReservation(intake, "u"), body, sha(body)) for intake, body in (("in-1", b"1"), ("in-2", b"2")))
    assert store.read("HR-001", first.version_id, sha(b"1")) == b"1"
    store.remove("HR-001", first.version_id, build_original_remover(cfg))
    assert not store.has_version("HR-001", first.version_id) and store.has_version("HR-001", second.version_id)
    store.remove("HR-001", first.version_id, build_original_remover(cfg))  # 이미 없음
    place = root / "HR-001"
    place.chmod(0o500)
    try:
        with pytest.raises(StorageAccessError):
            store.remove("HR-001", second.version_id, build_original_remover(cfg))
    finally:
        place.chmod(0o700)
    assert OriginalStore(store.storage).has_version("HR-001", second.version_id)


def test_everything_under_the_name_of_an_archived_version_goes(folder):
    store = ArchiveStore(FolderStorage(folder("archive"), "archive", versioned=False))
    assert store.read_all("v-1") == []
    store.put_once("v-1", b"{}", sha(b"{}"))
    store.put_once("v-2", b"[]", sha(b"[]"))
    assert store.read_all("v-1") == [b"{}"]
    store.remove("v-1")
    assert store.read_all("v-1") == [] and store.storage.read(archive_key("v-2")) == b"[]"


def test_the_notices_of_unread_text_exist():
    assert {name.removeprefix("WARN:CONVERT_") for name in UNREAD} <= NOTICES
