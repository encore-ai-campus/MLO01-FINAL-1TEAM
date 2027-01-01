"""Unit tests for S3 deletion, parquet error wrapping, offboarding midnight wrap, salary fullwidth colon, and batch review_again."""
import asyncio
import json
import uuid
from datetime import datetime, time, timezone
from types import SimpleNamespace

import pytest

from rag_pipeline.jobs import JobConfigError
from rag_pipeline.jobs.offboarding import time_left
from rag_pipeline.parquet_file import BrokenParquet, ParquetWriter, read_column, read_metadata, read_rows
from rag_pipeline.review_again import review_is_on
from rag_pipeline.storage.ports import StoredVersion
from rag_pipeline.storage.s3 import DELETE_AT_ONCE, S3Storage, _Kept
from rag_shared.cleanse import cleanse, mask_pii
from rag_shared.current_version import KST
from rag_shared.policy_settings.auto_classify import DEFAULT_AUTO_CLASSIFY


class _Paginator:
    def __init__(self, pages):
        self._pages = pages
        self.calls = []

    def paginate(self, **kwargs):
        self.calls.append(kwargs)
        return iter(self._pages)


class _FakeS3Client:
    def __init__(self, pages=()):
        self.paginator = _Paginator(pages)
        self.deleted = []

    def get_paginator(self, name):
        assert name == "list_object_versions"
        return self.paginator

    def delete_objects(self, *, Bucket, Delete):
        self.deleted.append((Bucket, list(Delete["Objects"])))
        return {}


def test_s3_delete_empty_skips_delete_objects():
    client = _FakeS3Client()
    storage = S3Storage(client, "bucket")
    storage.delete([])
    assert client.deleted == []


def test_s3_objects_paginates_and_filters_exact_key():
    place = "doc.md@00000000000000001@v1"
    pages = [
        {
            "Versions": [
                {"Key": place, "VersionId": "a1"},
                {"Key": place + "0", "VersionId": "other"},
            ],
            "DeleteMarkers": [{"Key": place, "VersionId": "m1"}],
        },
        {
            "Versions": [{"Key": place, "VersionId": "a2"}],
            "DeleteMarkers": [{"Key": place + "_extra", "VersionId": "m2"}],
        },
    ]
    client = _FakeS3Client(pages)
    storage = S3Storage(client, "bucket")
    kept = _Kept("doc.md", "v1", 10, datetime(2026, 1, 1, tzinfo=timezone.utc), place=place)
    storage.delete([kept])
    assert client.paginator.calls == [{"Bucket": "bucket", "Prefix": place}]
    assert client.deleted == [
        ("bucket", [{"Key": place, "VersionId": "a1"}, {"Key": place, "VersionId": "m1"}, {"Key": place, "VersionId": "a2"}])
    ]


def test_s3_delete_chunks_expanded_kept_objects():
    place = "doc.md@00000000000000001@v1"
    total = DELETE_AT_ONCE + 5
    pages = [{"Versions": [{"Key": place, "VersionId": f"v{i}"} for i in range(total)]}]
    client = _FakeS3Client(pages)
    storage = S3Storage(client, "bucket")
    kept = _Kept("doc.md", "v1", 10, datetime(2026, 1, 1, tzinfo=timezone.utc), place=place)
    storage.delete([kept])
    assert [len(batch) for _, batch in client.deleted] == [DELETE_AT_ONCE, 5]


def test_s3_delete_regular_version():
    client = _FakeS3Client()
    storage = S3Storage(client, "bucket")
    storage.delete([StoredVersion("doc.md", "v1", 10, datetime(2026, 1, 1, tzinfo=timezone.utc))])
    assert client.deleted == [("bucket", [{"Key": "doc.md", "VersionId": "v1"}])]


def test_parquet_read_errors_wrap_as_broken_parquet(tmp_path, monkeypatch):
    bad = tmp_path / "broken.parquet"
    bad.write_bytes(b"not a parquet file")
    with pytest.raises(BrokenParquet):
        read_metadata(bad)
    with pytest.raises(BrokenParquet):
        list(read_rows(bad))
    with pytest.raises(BrokenParquet):
        list(read_column(bad, "id"))

    good = tmp_path / "good.parquet"
    with ParquetWriter(good, {"id": "int"}, {"k": "v"}) as out:
        out.write([{"id": 1}])
    with pytest.raises(BrokenParquet):
        list(read_column(good, "missing"))

    class _BadMetaFile:
        metadata = SimpleNamespace(metadata={b"bad": b"\xff\xfe"})

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    monkeypatch.setattr("rag_pipeline.parquet_file._opened", lambda _path: _BadMetaFile())
    with pytest.raises(BrokenParquet):
        read_metadata(good)


def test_offboarding_time_left_handles_midnight_wrap():
    nightly = time(23, 55)
    during_after_midnight = datetime(2026, 12, 20, 0, 10, tzinfo=KST)
    with pytest.raises(JobConfigError):
        time_left(during_after_midnight, nightly)

    after_window = datetime(2026, 12, 20, 0, 30, tzinfo=KST)
    assert time_left(after_window, nightly) > 0


def test_salary_table_masks_fullwidth_colon():
    text = "| 성명： 홍길동 | 연봉： 5,200 |\n|---|---|\n| 입사 | 2026-03-02 |"
    masked, counts = mask_pii(cleanse(text), ["salary"])
    assert counts["salary"] == 1
    assert "[급여]" in masked
    assert "5,200" not in masked


def test_review_again_batch_branch_respects_auto_classify_and_changes():
    class _Conn:
        def __init__(self, account, stored):
            self.account, self.stored = account, stored

        async def fetchrow(self, _sql, _user_id):
            return self.account

        async def fetch(self, _sql, names):
            return [{"setting_key": n, "val": json.dumps(self.stored[n]), "version": 1} for n in names if n in self.stored]

    base_policy = DEFAULT_AUTO_CLASSIFY.model_dump(mode="json")
    account = {"role": "employee", "dept_code": "IT", "extra_depts": []}
    new = {"doc_type": "official_policy", "dept_owner": "IT", "allowed_depts": ["IT"], "security_level": "B"}
    now = {"doc_type": "official_policy", "security_level": "B"}
    fresh_job = SimpleNamespace(
        uploaded_by=uuid.UUID(int=1),
        trace_id="t-batch-new",
        from_batch=True,
        accepted_role="employee",
        accepted_doc_type=None,
        accepted_scope={"security_level": "B", "allowed_depts": ["IT"]},
    )
    job = SimpleNamespace(
        uploaded_by=uuid.UUID(int=1),
        trace_id="t-batch",
        from_batch=True,
        accepted_role="employee",
        accepted_doc_type="official_policy",
        accepted_scope={"security_level": "B", "allowed_depts": ["IT"]},
    )

    assert asyncio.run(review_is_on(_Conn(account, {"auto_classify": base_policy}), fresh_job, new, None)) is False
    assert asyncio.run(review_is_on(_Conn(account, {"auto_classify": base_policy}), fresh_job, new, now)) is True
    assert asyncio.run(review_is_on(_Conn(account, {"auto_classify": base_policy}), job, new, None)) is True
    assert asyncio.run(review_is_on(_Conn(account, {"auto_classify": base_policy}), job, new, now)) is False
    assert asyncio.run(review_is_on(_Conn(None, {"auto_classify": base_policy}), fresh_job, new, None)) is True
    assert asyncio.run(review_is_on(_Conn(account, {"auto_classify": base_policy | {"publish_clear": False}}), fresh_job, new, None)) is True
    assert asyncio.run(review_is_on(_Conn(account, {"auto_classify": base_policy}), fresh_job, new | {"dept_owner": "HR"}, None)) is True
    assert asyncio.run(review_is_on(_Conn(account, {"auto_classify": base_policy}), job, new, now | {"doc_type": "ojt_guide"})) is True
    assert asyncio.run(review_is_on(_Conn(account, {"auto_classify": base_policy}), job, new, now | {"security_level": "A"})) is True
