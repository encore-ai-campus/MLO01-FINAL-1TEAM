"""장기 감사 공간의 규칙(저장소 없이): 잠금의 기한과 판을 확인하고, 이 공간에서는 지우지 않음."""
import ast
from datetime import datetime, timedelta
from inspect import getsource
from pathlib import Path

import pytest

from rag_pipeline.config import Config
from rag_pipeline.jobs import archive
from rag_pipeline.storage import AuditArchive, StorageAddressError, StoredVersion, VersionRef, audit_archive
from rag_shared.current_version import KST

NOW = datetime(2028, 2, 29, 3, 0, 0, 123456, KST)


class Store:
    """쓴 것 하나를 기억하는 저장소."""
    url = "s3://audit"

    def __init__(self, version="v1", shift=timedelta(0)):
        self.version, self.shift, self.until = version, shift, None

    def put(self, key, body, sha256, *, media_type, lock_until=None):
        self.until = lock_until
        return self.version

    def find(self, key, version_id=None):
        return StoredVersion(key, self.version, 1, NOW, locked_until=self.until and self.until + self.shift)

    def download(self, key, version_id, to):
        to.write_bytes(b"x")


@pytest.fixture
def path(tmp_path) -> Path:
    file = tmp_path / "quarter"
    file.write_bytes(b"x")
    return file


def test_a_file_is_locked_for_three_whole_years_in_whole_seconds(path):
    store = Store()
    space = AuditArchive(store, locks=True)
    ref = space.put("audit/2026_q4.parquet", path, NOW)
    assert ref == VersionRef("s3://audit/audit/2026_q4.parquet", "v1") and store.until.microsecond == 0
    assert datetime(2031, 3, 1, 3, tzinfo=KST) <= store.until <= datetime(2031, 3, 2, tzinfo=KST)
    assert space.fetch(ref, path, NOW).locked_until == store.until


@pytest.mark.parametrize("store", [Store(shift=timedelta(days=-2)), Store()], ids=["too_short", "no_lock"])
def test_a_file_without_the_whole_lock_is_not_accepted(path, store):
    space = AuditArchive(store, locks=True)
    ref = space.put("k", path, NOW)
    if not store.shift:
        store.until = None  # 누구나 풀 수 있는 잠금은 저장소가 비워서 알림
    with pytest.raises(ValueError):
        space.fetch(ref, path, NOW)


def test_a_place_that_keeps_no_versions_or_another_place_is_refused(path):
    with pytest.raises(ValueError):
        AuditArchive(Store(version="null"), locks=True).put("k", path, NOW)
    with pytest.raises(StorageAddressError):
        AuditArchive(Store(), locks=True).fetch(VersionRef("s3://other/k", "v1"), path, NOW)


@pytest.mark.parametrize("module", [archive, audit_archive])
def test_nothing_here_deletes_an_archived_file(module):
    assert not [node for node in ast.walk(ast.parse(getsource(module))) if isinstance(node, ast.Attribute) and "delete" in node.attr]


@pytest.mark.parametrize("name", ["raw_bucket", "chunk_archive_bucket", "law_raw_bucket", "lineage_lake_bucket"])
def test_the_store_is_not_shared_with_another_space(name):
    fields = {"raw_bucket": "raw", name: "one"}
    with pytest.raises(ValueError, match="AUDIT_ARCHIVE_STORE"):
        Config("postgresql://x", **fields, audit_archive_store="s3://one/")
    assert Config("postgresql://x", **fields, audit_archive_store="s3://two").audit_archive_store == "s3://two"
