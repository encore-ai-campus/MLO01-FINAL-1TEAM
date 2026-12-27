"""장기 감사 공간의 규칙(저장소 없이): 잠금의 기한과 판을 확인하고, 이 공간에서는 지우지 않음."""
import ast
from dataclasses import replace
from datetime import datetime, timedelta
from inspect import getsource
from pathlib import Path

import pytest
from storage_fakes import MemoryStorage

from rag_pipeline.config import Config
from rag_pipeline.jobs import archive
from rag_pipeline.storage import AuditArchive, StorageAccessError, StorageAddressError, StorageContentError, VersionRef, audit_archive
from rag_shared.current_version import KST

NOW = datetime(2028, 2, 29, 3, 0, 0, 123456, KST)


REF_KEY = "audit/2026_q4.parquet"


@pytest.fixture
def path(tmp_path) -> Path:
    file = tmp_path / "quarter"
    file.write_bytes(b"x")
    return file


def test_a_file_is_locked_for_three_whole_years_in_whole_seconds(path):
    store = MemoryStorage()
    space = AuditArchive(store)
    space.check()
    ref = space.put(REF_KEY, path, NOW)
    until = store.find(REF_KEY).locked_until
    assert ref == space.latest(REF_KEY) and ref.uri == "store://audit/audit/2026_q4.parquet" and until.microsecond == 0
    assert datetime(2031, 3, 1, 3, tzinfo=KST) <= until <= datetime(2031, 3, 2, tzinfo=KST)
    assert space.fetch(ref, path, NOW).locked_until == until


@pytest.mark.parametrize("until", [None, NOW + timedelta(days=1094)], ids=["anyone_may_unlock", "too_short"])
def test_a_file_without_the_whole_lock_is_not_accepted(path, until):
    store = MemoryStorage()
    space = AuditArchive(store)
    ref = space.put(REF_KEY, path, NOW)
    held = store.held[REF_KEY][0]
    held.stored = replace(held.stored, locked_until=until)
    with pytest.raises(StorageContentError):
        space.fetch(ref, path, NOW)


def test_a_place_that_keeps_no_versions_or_another_place_is_refused(path):
    with pytest.raises(RuntimeError, match="판을 남기는"):
        AuditArchive(MemoryStorage(versions=False)).check()
    with pytest.raises(StorageAddressError):
        AuditArchive(MemoryStorage()).fetch(VersionRef("store://original/k", "v1"), path, NOW)


def test_without_a_lock_the_account_must_be_unable_to_delete(path, monkeypatch):
    store = MemoryStorage(lock=False)
    with pytest.raises(RuntimeError, match="지울 수 있습니다"):
        AuditArchive(store).check()

    def denied(versions):
        raise StorageAccessError("no")
    monkeypatch.setattr(store, "delete", denied)
    space = AuditArchive(store)
    for _ in range(3):
        space.check()
    assert [len(held) for held in store.held.values()] == [1]  # 확인용 파일은 하나
    assert space.fetch(space.put(REF_KEY, path, NOW), path, NOW).locked_until is None


@pytest.mark.parametrize("module", [archive, audit_archive])
def test_nothing_here_deletes_an_archived_file(module):
    assert not [node for node in ast.walk(ast.parse(getsource(module))) if isinstance(node, ast.Attribute) and "delete" in node.attr]


@pytest.mark.parametrize("name", ["raw_bucket", "chunk_archive_bucket", "law_raw_store", "lineage_lake_url"])
def test_the_store_is_not_shared_with_another_space(name):
    fields = {"raw_bucket": "raw", name: "s3://one" if name.endswith(("store", "url")) else "one"}
    with pytest.raises(ValueError, match="AUDIT_ARCHIVE_STORE"):
        Config("postgresql://x", **fields, audit_archive_store="s3://one")
    assert Config("postgresql://x", **fields, audit_archive_store="s3://two").store_urls["audit"] == "s3://two"
