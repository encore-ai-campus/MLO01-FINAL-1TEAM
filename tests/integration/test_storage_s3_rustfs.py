"""실제 RustFS(RAG_RECOVERY_S3)에 대한 S3 저장소 어댑터 계약 시험(판 목록 순서 · 같은 시각 판 · 보관본 고정)."""
import hashlib
from time import sleep
from uuid import uuid4

import pytest
from test_ingest_reservation_recovery import rustfs

from rag_pipeline.storage import (
    ArchiveStore,
    LawRawStore,
    OriginalStore,
    S3Storage,
    StorageContentError,
    StorageNotFoundError,
    UploadReservation,
    VersionRef,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_rustfs_original_store_versions_order_distinct_and_same_second():
    """RustFS 에서 서로 다른 초 · 같은 초 연속 업로드 모두 versions() 가 새것부터 순서를 지킨다."""
    with rustfs() as (s3, bucket):
        store = OriginalStore(S3Storage(s3, bucket))
        store.check()

        # 1) 서로 다른 시각(1초 간격) + 같은 접두어의 다른 키 격리 확인
        doc_id = "IT-FIN-S3-ORD-1"
        r1 = store.put_version(doc_id, UploadReservation("in-1", "actor-1"), b"v1", _sha(b"v1"))
        sleep(1.1)
        r2 = store.put_version(doc_id, UploadReservation("in-2", "actor-1"), b"v2", _sha(b"v2"))
        store.put_version(doc_id + "-extra", UploadReservation("in-x", "actor-1"), b"vx", _sha(b"vx"))
        assert store.versions(doc_id) == [r2.version_id, r1.version_id]
        assert store.has_version(doc_id, r1.version_id) is True
        assert store.has_version(doc_id, "00000000-0000-0000-0000-000000000000") is False
        assert store.read_version(r1, _sha(b"v1")) == b"v1"
        assert store.read_version(r2, _sha(b"v2")) == b"v2"

        # 2) 없는 판 · 해시 불일치 · 예약 대조 · 버전 관리 꺼진 버킷 거부
        with pytest.raises(StorageContentError):
            store.read_version(r1, "0" * 64)
        with pytest.raises(StorageNotFoundError):
            store.read_version(VersionRef(r1.uri, "00000000-0000-0000-0000-000000000000"), _sha(b"v1"))
        assert store.find_reserved(doc_id, UploadReservation("in-2", "actor-1", size=2, sha256=_sha(b"v2"))) == r2

        unversioned = bucket + "-cold"
        s3.create_bucket(Bucket=unversioned)
        with pytest.raises(RuntimeError, match="버전 관리"):
            OriginalStore(S3Storage(s3, unversioned)).check()

        # 3) 같은 시각(LastModified)에 올라간 판들: list_object_versions 원문에 같은 LastModified 쌍이 실제로 있는지 확인한다.
        same_doc = "IT-FIN-S3-ORD-SAME"
        same_key = f"{same_doc}.md"
        refs = []
        for idx in range(5):
            body = f"same-second-body-{idx}".encode()
            refs.append(store.put_version(same_doc, UploadReservation(f"in-s-{idx}", "actor-1"), body, _sha(body)))
        raw_pages = s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=same_key)
        raw_versions = [v for page in raw_pages for v in page.get("Versions", []) if v["Key"] == same_key]
        timestamps = [v["LastModified"] for v in raw_versions]
        if len(timestamps) <= len(set(timestamps)):
            pytest.skip("RustFS list_object_versions 에서 같은 LastModified 시각 쌍을 만들지 못함")
        assert store.versions(same_doc) == [v["VersionId"] for v in raw_versions]
        assert store.versions(same_doc) == [ref.version_id for ref in reversed(refs)]


def test_rustfs_archive_store_put_once_read_pinned_and_check():
    with rustfs() as (s3, raw_bucket):
        archive_bucket = raw_bucket + "-archive"
        s3.create_bucket(Bucket=archive_bucket)
        s3.put_bucket_versioning(Bucket=archive_bucket, VersioningConfiguration={"Status": "Enabled"})

        store = ArchiveStore(S3Storage(s3, archive_bucket))
        store.check()

        vid = uuid4()
        payload = b'{"version_id":"v","chunks":[]}'
        sha = _sha(payload)
        first = store.put_once(vid, payload, sha)
        assert first is not None and store.matches_uri(vid, first.uri)
        # 이미 존재하는 키는 412 로 None 을 돌려주고, 판 ID 조회(latest_ref) + 고정 읽기(read_pinned)로 검증한다.
        assert store.put_once(vid, payload, sha) is None
        other = b'{"version_id":"v","chunks":[1]}'
        assert store.put_once(vid, other, _sha(other)) is None
        assert store.latest_ref(vid) == first

        assert store.read_pinned(first, sha) == payload
        with pytest.raises(StorageContentError):
            store.read_pinned(first, _sha(other))
        with pytest.raises(StorageContentError):
            store.read_pinned(first, "0" * 64)

        cold = raw_bucket + "-archive-cold"
        s3.create_bucket(Bucket=cold)
        with pytest.raises(RuntimeError, match="must have versioning enabled"):
            ArchiveStore(S3Storage(s3, cold)).check()


def test_rustfs_law_raw_is_never_overwritten():
    with rustfs() as (s3, bucket):
        store, key = LawRawStore(S3Storage(s3, bucket)), "law/LAW-API-001872/20261208-285279.json"
        assert [store.put_once(key, body) for body in (b"one", b"one", b"two")] == [f"s3://{bucket}/{key}"] * 2 + [None]
        assert s3.get_object(Bucket=bucket, Key=key)["Body"].read() == b"one"
