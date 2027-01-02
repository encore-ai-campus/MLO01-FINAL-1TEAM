"""저장소 포트 계약 시험(Memory 가짜 · S3 어댑터 공통) 및 S3 어댑터 · 주소 함수 단위 시험."""
import base64
import hashlib
import io
import uuid
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ChecksumError, ClientError, EndpointConnectionError, FlexibleChecksumError
from botocore.stub import ANY, Stubber
from storage_fakes import MemoryArchiveStore, MemoryLawRawStore, MemoryOriginalStore, MemoryStorage

from rag_pipeline.storage import (
    ArchiveStore,
    LawRawStore,
    OriginalStore,
    S3Storage,
    StorageAccessError,
    StorageAddressError,
    StorageContentError,
    StorageNotFoundError,
    StorageRequestError,
    StorageTransientError,
    UploadReservation,
    VersionRef,
    archive_key,
    archive_uri,
    law_raw_key,
    original_key,
    original_uri,
    store_error_code,
    store_uri,
)
from rag_pipeline.storage.address import pinned_key
from rag_shared.policy_settings import STORED_SQL

BASE_TIME = datetime(2026, 12, 2, 10, 0, 0, tzinfo=timezone.utc)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _b64(sha256: str) -> str:
    return base64.b64encode(bytes.fromhex(sha256)).decode()


class _InMemoryS3Client:
    """S3 어댑터 계약 시험용 최소 S3 호환 클라이언트(IfNoneMatch · VersionId · ChecksumSHA256 · 페이징 지원)."""

    def __init__(self, *, versioning_status: str | None = "Enabled", page_size: int = 2) -> None:
        self.versioning_status = versioning_status
        self.page_size = page_size
        self.closed = False
        self.objects: dict[tuple[str, str], list[dict]] = {}
        self.fail: dict[str, Exception] = {}
        self._clock = BASE_TIME

    def close(self) -> None:
        self.closed = True

    def get_bucket_versioning(self, *, Bucket):
        if exc := self.fail.get("versioning"):
            raise exc
        return {} if self.versioning_status is None else {"Status": self.versioning_status}

    def put_object(self, *, Bucket, Key, Body, Metadata=None, ChecksumSHA256=None, IfNoneMatch=None, **_kwargs):
        if exc := self.fail.get("put"):
            raise exc
        existing = self.objects.get((Bucket, Key), [])
        if IfNoneMatch == "*" and existing:
            raise ClientError(
                {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}},
                "PutObject",
            )
        digest = _sha(Body)
        if ChecksumSHA256 is not None and ChecksumSHA256 != _b64(digest):
            raise ClientError(
                {"Error": {"Code": "BadDigest"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
                "PutObject",
            )
        self._clock += timedelta(seconds=1)
        vid = uuid.uuid4().hex
        self.objects.setdefault((Bucket, Key), []).append({
            "Key": Key,
            "VersionId": vid,
            "Body": Body,
            "Metadata": dict(Metadata or {}),
            "ChecksumSHA256": _b64(digest),
            "ContentLength": len(Body),
            "LastModified": self._clock,
            "listed": True,
        })
        return {"VersionId": vid}

    def _find(self, bucket: str, key: str, version_id: str | None):
        entries = self.objects.get((bucket, key), [])
        if not entries:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "GetObject",
            )
        if version_id is None:
            return entries[-1]
        for entry in entries:
            if entry["VersionId"] == version_id:
                return entry
        raise ClientError(
            {"Error": {"Code": "NoSuchVersion"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
            "GetObject",
        )

    def delete_version(self, bucket: str, key: str, version_id: str) -> None:
        if (bucket, key) in self.objects:
            self.objects[(bucket, key)] = [e for e in self.objects[(bucket, key)] if e["VersionId"] != version_id]

    def head_object(self, *, Bucket, Key, VersionId=None):
        if exc := self.fail.get("head"):
            raise exc
        entry = self._find(Bucket, Key, VersionId)
        return {
            "VersionId": entry["VersionId"],
            "Metadata": dict(entry["Metadata"]),
            "ContentLength": entry["ContentLength"],
        }

    def get_object(self, *, Bucket, Key, VersionId=None, **_kwargs):
        if exc := self.fail.get("get"):
            raise exc
        entry = self._find(Bucket, Key, VersionId)
        return {
            "Body": io.BytesIO(entry["Body"]),
            "VersionId": entry["VersionId"],
            "Metadata": dict(entry["Metadata"]),
            "ContentLength": entry["ContentLength"],
            "ChecksumSHA256": entry["ChecksumSHA256"],
        }

    def get_paginator(self, operation):
        assert operation == "list_object_versions"
        return self

    def paginate(self, *, Bucket, Prefix):
        if exc := self.fail.get("list"):
            raise exc
        rows = []
        for (bucket, key), entries in sorted(self.objects.items()):
            if bucket != Bucket or not key.startswith(Prefix):
                continue
            for entry in reversed(entries):
                if entry["listed"]:
                    rows.append({
                        "Key": key,
                        "VersionId": entry["VersionId"],
                        "LastModified": entry["LastModified"],
                    })
        for i in range(0, max(len(rows), 1), self.page_size):
            yield {"Versions": rows[i : i + self.page_size], "IsTruncated": i + self.page_size < len(rows)}


def _memory_error_injector(store):
    def inject(kind: str) -> None:
        store.fail["open"] = {
            "missing": StorageNotFoundError("missing"),
            "access": StorageAccessError("denied"),
            "request": StorageRequestError("bad request"),
            "transient": StorageTransientError("transient"),
        }[kind]

    return inject


def _s3_error_injector(client, *, transient: Exception):
    def inject(kind: str) -> None:
        client.fail["get"] = {
            "missing": ClientError({"Error": {"Code": "NoSuchVersion"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject"),
            "access": ClientError({"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "GetObject"),
            "request": ClientError({"Error": {"Code": "InvalidArgument"}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "GetObject"),
            "transient": transient,
        }[kind]

    return inject


def _make_original(backend: str, *, bucket: str = "raw", versioning: bool = True):
    if backend == "memory":
        store = MemoryOriginalStore(bucket=bucket, versioning_enabled=versioning)
        return store, store.set_modified, store.hide_from_listing, _memory_error_injector(store)

    client = _InMemoryS3Client(versioning_status="Enabled" if versioning else "Suspended")
    store = OriginalStore(S3Storage(client, bucket))

    def set_modified(doc_id: str, version_id: str, ts: datetime) -> None:
        for entry in client.objects[(bucket, original_key(doc_id))]:
            if entry["VersionId"] == version_id:
                entry["LastModified"] = ts

    def hide(doc_id: str, version_id: str) -> None:
        for entry in client.objects[(bucket, original_key(doc_id))]:
            if entry["VersionId"] == version_id:
                entry["listed"] = False

    transient = ClientError({"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 503}}, "GetObject")
    return store, set_modified, hide, _s3_error_injector(client, transient=transient)


def _remove_original(backend: str, store, doc_id: str, version_id: str) -> None:
    if backend == "memory":
        store.remove_version(doc_id, version_id)
    else:
        store.storage.client.delete_version(store.storage.bucket, original_key(doc_id), version_id)


def _inject_has_version_error(backend: str, store, kind: str) -> None:
    if backend == "memory":
        store.fail["find"] = {
            "missing": StorageNotFoundError("missing"),
            "access": StorageAccessError("denied"),
            "request": StorageRequestError("bad request"),
            "transient": StorageTransientError("transient"),
        }[kind]
    else:
        store.storage.client.fail["head"] = {
            "missing": ClientError({"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject"),
            "access": ClientError({"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "HeadObject"),
            "request": ClientError({"Error": {"Code": "InvalidArgument"}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "HeadObject"),
            "transient": ClientError({"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 503}}, "HeadObject"),
        }[kind]


def _make_archive(backend: str, *, bucket: str = "archive", versioning: bool = True):
    if backend == "memory":
        store = MemoryArchiveStore(bucket=bucket, versioning_enabled=versioning)
        return store, _memory_error_injector(store)

    client = _InMemoryS3Client(versioning_status="Enabled" if versioning else None)
    store = ArchiveStore(S3Storage(client, bucket))
    return store, _s3_error_injector(client, transient=EndpointConnectionError(endpoint_url="http://127.0.0.1"))


# --- 주소 함수 계약 --------------------------------------------------------------------------------------------

def test_address_helpers_build_parse_and_check_bucket():
    vid = uuid.uuid4()
    assert original_key("IT-FIN-001") == "IT-FIN-001.md"
    assert archive_key(vid) == f"content/{vid}.json"
    assert original_uri("IT-FIN-001") == "store://original/IT-FIN-001.md"
    assert archive_uri(vid) == f"store://archive/content/{vid}.json"
    here = MemoryStorage("s3://arc-bkt")
    for uri in (archive_uri(vid), f"s3://arc-bkt/content/{vid}.json"):  # 앞서 적은 주소는 그 버킷을 쓰는 동안만
        assert pinned_key(VersionRef(uri, "v1"), here, "archive") == f"content/{vid}.json"
        assert ArchiveStore(here).matches_uri(vid, uri)
    for bad in (None, "", "http://raw/a.md", "s3://only-bucket", "s3://arc-bkt/", "s3:///key.md", "store://archive/", "store://original/content/a.json",
                f"s3://raw-bkt/content/{vid}.json", store_uri("law", "a.json")):
        assert not ArchiveStore(here).matches_uri(vid, bad)
        with pytest.raises(StorageAddressError):
            pinned_key(VersionRef(bad, "v1"), here, "archive")
    for unpinned in (None, "", "null"):
        with pytest.raises(StorageAddressError):
            pinned_key(VersionRef(archive_uri(vid), unpinned), here, "archive")


# --- OriginalStore 공통 계약(포트 가짜 · S3 어댑터) -----------------------------------------------------------

@pytest.mark.parametrize("backend", ["memory", "s3"])
def test_original_store_versions_order_same_timestamp_and_unlisted(backend):
    store, set_modified, hide, _ = _make_original(backend)
    res = UploadReservation("intake-1", "actor-1")
    v1 = store.put_version("DOC-1", res, b"first", _sha(b"first"))
    v2 = store.put_version("DOC-1", res, b"second", _sha(b"second"))
    v3 = store.put_version("DOC-1", res, b"third", _sha(b"third"))
    # 접두어가 같은 다른 문서 키는 섞이지 않아야 한다.
    store.put_version("DOC-10", res, b"other", _sha(b"other"))

    assert store.versions("DOC-1") == [v3.version_id, v2.version_id, v1.version_id]

    # 같은 시각(초)에 올라간 두 판은 목록 순서(새것부터)를 그대로 유지한다.
    same_ts = BASE_TIME + timedelta(seconds=10)
    set_modified("DOC-1", v1.version_id, BASE_TIME + timedelta(seconds=1))
    set_modified("DOC-1", v2.version_id, same_ts)
    set_modified("DOC-1", v3.version_id, same_ts)
    assert store.versions("DOC-1") == [v3.version_id, v2.version_id, v1.version_id]

    # 목록에서 빠진 판은 versions() 에서 빠지지만, 그 자체 버전 읽기나 없는 판 조회와 구분된다.
    hide("DOC-1", v3.version_id)
    assert store.versions("DOC-1") == [v2.version_id, v1.version_id]
    assert store.read_version(v2, _sha(b"second")) == b"second"
    with pytest.raises(StorageNotFoundError):
        store.read_version(VersionRef(v1.uri, "missing-ver"), _sha(b"first"))


@pytest.mark.parametrize("backend", ["memory", "s3"])
def test_original_store_checksum_mismatch_wrong_bucket_and_find_reserved(backend):
    store, _, _, _ = _make_original(backend, bucket="raw")
    data = b"# heading\nbody\n"
    sha = _sha(data)
    reservation = UploadReservation("in-1", "actor-1", size=len(data), sha256=sha)
    ref = store.put_version("DOC-2", reservation, data, sha)
    assert store.read_version(ref, sha) == data
    assert store.find_reserved("DOC-2", reservation) == ref
    assert store.find_reserved("DOC-2", UploadReservation("other-in", "actor-1", size=len(data), sha256=sha)) is None

    with pytest.raises(StorageContentError):
        store.read_version(ref, "0" * 64)
    with pytest.raises(StorageAddressError):
        store.read_version(VersionRef("s3://wrong-bucket/DOC-2.md", ref.version_id), sha)
    with pytest.raises(StorageAddressError):
        store.read_version(VersionRef("not-an-s3-uri", ref.version_id), sha)

    # 같은 intake_id 로 다른 내용이 올라온 경우 모호하므로 StorageContentError.
    conflict = b"# different bytes\n"
    store.put_version("DOC-2", UploadReservation("in-1", "actor-1"), conflict, _sha(conflict))
    with pytest.raises(StorageContentError):
        store.find_reserved("DOC-2", reservation)


@pytest.mark.parametrize("backend", ["memory", "s3"])
@pytest.mark.parametrize("kind, exc_type", [
    ("missing", StorageNotFoundError),
    ("access", StorageAccessError),
    ("request", StorageRequestError),
    ("transient", StorageTransientError),
])
def test_original_store_four_error_categories(backend, kind, exc_type):
    store, _, _, inject_error = _make_original(backend)
    ref = store.put_version("DOC-ERR", UploadReservation("in-1", "actor-1"), b"body", _sha(b"body"))
    inject_error(kind)
    with pytest.raises(exc_type) as caught:
        store.read_version(ref, _sha(b"body"))
    assert caught.value.kind == kind


@pytest.mark.parametrize("backend", ["memory", "s3"])
def test_original_store_check_enforces_versioning(backend):
    ok_store, _, _, _ = _make_original(backend, versioning=True)
    ok_store.check()
    bad_store, _, _, _ = _make_original(backend, versioning=False)
    with pytest.raises(RuntimeError, match="버전 관리"):
        bad_store.check()


@pytest.mark.parametrize("backend", ["memory", "s3"])
def test_original_store_has_version_and_error_categories(backend):
    store, _, hide, _ = _make_original(backend)
    ref = store.put_version("DOC-HAS", UploadReservation("in-1", "actor-1"), b"v1", _sha(b"v1"))
    assert store.has_version("DOC-HAS", ref.version_id) is True

    # 목록에서 숨겨도 저장소에 남아 있으면 has_version 은 True 다.
    hide("DOC-HAS", ref.version_id)
    assert ref.version_id not in store.versions("DOC-HAS")
    assert store.has_version("DOC-HAS", ref.version_id) is True

    # 실제로 지워졌거나 없는 판 ID · 빈/null 판 ID 는 False 다.
    _remove_original(backend, store, "DOC-HAS", ref.version_id)
    assert store.has_version("DOC-HAS", ref.version_id) is False
    assert store.has_version("DOC-HAS", "missing-ver") is False
    assert store.has_version("DOC-HAS", "") is False
    assert store.has_version("DOC-HAS", "null") is False

    # 오류 네 갈래 계약: missing 은 False, 권한 · 요청 · 일시는 예외 그대로 올린다.
    _inject_has_version_error(backend, store, "missing")
    assert store.has_version("DOC-HAS", "any-ver") is False
    for kind, exc_type in (
        ("access", StorageAccessError),
        ("request", StorageRequestError),
        ("transient", StorageTransientError),
    ):
        store.storage.__dict__.get("fail", {}).clear()
        there = store.put_version("DOC-HAS", UploadReservation(f"in-{kind}", "actor-1"), b"v2", _sha(b"v2"))
        _inject_has_version_error(backend, store, kind)
        with pytest.raises(exc_type) as caught:
            store.has_version("DOC-HAS", there.version_id)
        assert caught.value.kind == kind


@pytest.mark.parametrize("backend", ["memory", "s3"])
def test_worker_listing_lag_retry_and_superseded_reason_contract(backend, caplog):
    """계획 v1.4 §2.3 · §4: 목록 늦음 4가지 시나리오와 SKIP:SUPERSEDED 판단 근거 로그를 메모리 · S3 양쪽에서 검증."""
    import asyncio

    from rag_pipeline.worker import Claimed, JobError, Worker

    store, _, hide, _ = _make_original(backend)
    doc_id = "IT-FIN-LAG"
    body1 = b"# v1\nBODY_V1_DO_NOT_LOG\n"
    body2 = b"# v2\nBODY_V2_DO_NOT_LOG\n"
    body3 = b"# v3\nBODY_V3_DO_NOT_LOG\n"
    v1 = store.put_version(doc_id, UploadReservation("in-1", "actor-1"), body1, _sha(body1))
    v2 = store.put_version(doc_id, UploadReservation("in-2", "actor-1"), body2, _sha(body2))
    v3 = store.put_version(doc_id, UploadReservation("in-3", "actor-1"), body3, _sha(body3))

    class FakeConn:
        def __init__(self, done: list[str]) -> None:
            self.done = done
            self.fetches = 0

        async def fetch(self, sql, *args):
            self.fetches += 1
            return [{"object_version_id": vid, "purged": False, "accepted_at": None} for vid in self.done]

    def job_for(ref: VersionRef, raw: bytes, trace: str) -> Claimed:
        return Claimed(uuid.uuid4(), doc_id, 0, trace, uuid.uuid4(), ref.uri, ref.version_id, _sha(raw), uuid.uuid4())

    # 트랜잭션 밖인지는 가짜 연결로 볼 수 없어 실제 PG 시험(test_pipeline_worker.py)이 맡는다.
    has_calls: list[tuple[str, str]] = []
    real_has_version = store.has_version

    def spy_has_version(d: str, vid: str) -> bool:
        has_calls.append((d, vid))
        return real_has_version(d, vid)

    store.has_version = spy_has_version
    worker = Worker(pool=None, original_store=store, embedder=None, tok=None)

    # (라) 목록 정상: 새 판 v3(목록 0번)는 통과하고 건너뛰지 않음, 옛 판 v2(목록 1번)는 v3(목록 0번)에 의해 SKIP:SUPERSEDED + 근거 로그.
    conn_norm = FakeConn([v2.version_id])
    text, order = asyncio.run(worker._read(conn_norm, job_for(v3, body3, "trace-normal-new")))
    assert text.text == body3.decode() and order == [v3.version_id, v2.version_id, v1.version_id]
    assert conn_norm.fetches == 1 and has_calls == []
    caplog.clear()
    with caplog.at_level("INFO"):
        assert asyncio.run(worker._superseded(conn_norm, job_for(v3, body3, "trace-normal-new"), order)) is False
    assert not [r for r in caplog.records if getattr(r, "event", None) == "worker.superseded"]

    conn_old = FakeConn([v3.version_id])
    text_old, order_old = asyncio.run(worker._read(conn_old, job_for(v2, body2, "trace-normal-old")))
    assert text_old.text == body2.decode() and has_calls == []
    caplog.clear()
    with caplog.at_level("INFO"):
        assert asyncio.run(worker._superseded(conn_old, job_for(v2, body2, "trace-normal-old"), order_old)) is True
    recs = [r for r in caplog.records if getattr(r, "event", None) == "worker.superseded"]
    assert len(recs) == 1
    assert getattr(recs[0], "code", None) == "SKIP:SUPERSEDED"
    assert getattr(recs[0], "trace_id", None) == "trace-normal-old"
    msg = recs[0].getMessage()
    assert f"version={v2.version_id}" in msg and "pos=1/3" in msg
    assert f"prior={v3.version_id}" in msg and "prior_pos=0" in msg
    assert "BODY_V2_DO_NOT_LOG" not in msg and "BODY_V3_DO_NOT_LOG" not in msg

    # (가) 자기 판을 hide_from_listing → has_version 없이 즉시 TEMP:STORE_READ.
    hide(doc_id, v3.version_id)
    conn_self = FakeConn([v2.version_id])
    with pytest.raises(JobError) as self_err:
        asyncio.run(worker._read(conn_self, job_for(v3, body3, "trace-self-hidden")))
    assert self_err.value.code == "TEMP:STORE_READ"
    assert conn_self.fetches == 0 and has_calls == []

    # (나) 끝난 판(v3)을 목록에서만 숨김(직접 has_version 은 True) → has_version 으로 확인 후 TEMP:STORE_READ.
    conn_done_hidden = FakeConn([v3.version_id])
    with pytest.raises(JobError) as done_err:
        asyncio.run(worker._read(conn_done_hidden, job_for(v2, body2, "trace-done-hidden")))
    assert done_err.value.code == "TEMP:STORE_READ"
    assert conn_done_hidden.fetches == 1
    assert has_calls == [(doc_id, v3.version_id)]

    # (다) 끝난 판(v3)이 저장소에서도 정말 없음 → _read 통과 후 _superseded=True(SKIP:SUPERSEDED) + prior_pos=missing 로그.
    has_calls.clear()
    _remove_original(backend, store, doc_id, v3.version_id)
    conn_gone = FakeConn([v3.version_id])
    text_gone, order_gone = asyncio.run(worker._read(conn_gone, job_for(v2, body2, "trace-done-gone")))
    assert text_gone.text == body2.decode() and order_gone == [v2.version_id, v1.version_id]
    assert conn_gone.fetches == 1
    assert has_calls == [(doc_id, v3.version_id)]
    caplog.clear()
    with caplog.at_level("INFO"):
        assert asyncio.run(worker._superseded(conn_gone, job_for(v2, body2, "trace-done-gone"), order_gone)) is True
    recs_gone = [r for r in caplog.records if getattr(r, "event", None) == "worker.superseded"]
    assert len(recs_gone) == 1
    assert getattr(recs_gone[0], "code", None) == "SKIP:SUPERSEDED"
    msg_gone = recs_gone[0].getMessage()
    assert f"version={v2.version_id}" in msg_gone and "pos=0/2" in msg_gone
    assert f"prior={v3.version_id}" in msg_gone and "prior_pos=missing" in msg_gone

    # has_version 권한 오류는 OPS:STORE_ACCESS 로 변환된다.
    store.has_version = real_has_version
    _inject_has_version_error(backend, store, "access")
    with pytest.raises(JobError) as access_err:
        asyncio.run(worker._read(conn_gone, job_for(v2, body2, "trace-head-access")))
    assert access_err.value.code == "OPS:STORE_ACCESS"


# --- ArchiveStore 공통 계약(포트 가짜 · S3 어댑터) ------------------------------------------------------------

@pytest.mark.parametrize("backend", ["memory", "s3"])
def test_archive_store_put_once_read_pinned_and_mismatch(backend):
    store, _ = _make_archive(backend, bucket="archive")
    vid = uuid.uuid4()
    payload = b'{"chunks":[{"chunk_index":1}]}'
    sha = _sha(payload)

    assert store.matches_uri(vid, archive_uri(vid)) and store.matches_uri(vid, f"s3://archive/content/{vid}.json")
    assert not store.matches_uri(vid, f"s3://raw/content/{vid}.json")

    first = store.put_once(vid, payload, sha)
    assert first is not None and first.uri == archive_uri(vid) and first.version_id
    # 이미 객체가 있으면 put_once 는 본문을 읽지 않고 None 을 돌려준다(412 / 없을 때만 쓰기).
    assert store.put_once(vid, payload, sha) is None
    other = b'{"chunks":[{"chunk_index":2}]}'
    assert store.put_once(vid, other, _sha(other)) is None

    # 기존 판 ID 조회(latest_ref) + 고정 읽기(read_pinned)로 내용 · 해시를 한 번만 대조한다.
    resolved = store.latest_ref(vid)
    assert resolved == first
    assert store.read_pinned(resolved, sha) == payload
    with pytest.raises(StorageContentError):
        store.read_pinned(resolved, _sha(other))
    with pytest.raises(StorageContentError):
        store.read_pinned(first, "0" * 64)
    with pytest.raises(StorageAddressError):
        store.read_pinned(VersionRef(f"s3://other-bucket/content/{vid}.json", first.version_id), sha)
    with pytest.raises(StorageNotFoundError):
        store.read_pinned(VersionRef(first.uri, "missing-ver"), sha)
    with pytest.raises(StorageNotFoundError):
        store.latest_ref(uuid.uuid4())


@pytest.mark.parametrize("backend", ["memory", "s3"])
@pytest.mark.parametrize("kind, exc_type", [
    ("missing", StorageNotFoundError),
    ("access", StorageAccessError),
    ("request", StorageRequestError),
    ("transient", StorageTransientError),
])
def test_archive_store_four_error_categories(backend, kind, exc_type):
    store, inject_error = _make_archive(backend)
    vid = uuid.uuid4()
    payload = b'{"chunks":[]}'
    ref = store.put_once(vid, payload, _sha(payload))
    inject_error(kind)
    with pytest.raises(exc_type) as caught:
        store.read_pinned(ref, _sha(payload))
    assert caught.value.kind == kind


@pytest.mark.parametrize("backend", ["memory", "s3"])
def test_archive_store_check_enforces_versioning(backend):
    ok_store, _ = _make_archive(backend, versioning=True)
    ok_store.check()
    bad_store, _ = _make_archive(backend, versioning=False)
    with pytest.raises(RuntimeError, match="판 ID 를 주지 않습니다"):
        bad_store.check()


# --- S3 어댑터 전용 wire · KMS · PUT 실패 판정 · ChecksumError 시험(botocore Stubber) --------------------------

def _stub_client():
    return boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")


def test_s3_original_put_sends_kms_checksum_and_metadata():
    client = _stub_client()
    store = OriginalStore(S3Storage(client, "raw", kms_key_id="arn:aws:kms:key/1"))
    data = b"# doc\nbody\n"
    sha = _sha(data)
    captured = []
    client.meta.events.register("before-parameter-build.s3.PutObject", lambda params, **_: captured.append(dict(params)))
    with Stubber(client) as stub:
        stub.add_response(
            "put_object",
            {"VersionId": "ver-kms-1"},
            {
                "Bucket": "raw",
                "Key": "IT-FIN-010.md",
                "Body": ANY,
                "ContentType": "text/markdown; charset=utf-8",
                "ChecksumSHA256": _b64(sha),
                "Metadata": {"intake_id": "in-1", "uploaded_by": "u-1"},
                "ServerSideEncryption": "aws:kms",
                "SSEKMSKeyId": "arn:aws:kms:key/1",
            },
        )
        ref = store.put_version("IT-FIN-010", UploadReservation("in-1", "u-1"), data, sha)
        stub.assert_no_pending_responses()
    assert ref == VersionRef("store://original/IT-FIN-010.md", "ver-kms-1")
    assert captured[0]["Body"] == data


def test_build_original_store_wires_config_kms_key_id_into_put_object(monkeypatch):
    """P3-3: Config.kms_key_id 가 build_original_store 를 거쳐 S3 PutObject 의 SSE-KMS 인자로 전달된다."""
    from rag_pipeline.config import Config
    from rag_pipeline.storage import build_original_store
    from rag_pipeline.storage import s3 as s3_adapter

    client = _stub_client()
    monkeypatch.setattr(s3_adapter, "make_s3_client", lambda _cfg, *, max_attempts=None, key=None: client)
    cfg = Config(database_url="postgresql://unused/x", raw_bucket="raw", kms_key_id="arn:aws:kms:key/cfg-1")
    store = build_original_store(cfg)
    assert store.storage._encryption["SSEKMSKeyId"] == "arn:aws:kms:key/cfg-1"

    data = b"# doc\nbody\n"
    sha = _sha(data)
    with Stubber(client) as stub:
        stub.add_response(
            "put_object",
            {"VersionId": "ver-cfg-kms"},
            {
                "Bucket": "raw",
                "Key": "IT-FIN-011.md",
                "Body": ANY,
                "ContentType": "text/markdown; charset=utf-8",
                "ChecksumSHA256": _b64(sha),
                "Metadata": {"intake_id": "in-cfg", "uploaded_by": "u-cfg"},
                "ServerSideEncryption": "aws:kms",
                "SSEKMSKeyId": "arn:aws:kms:key/cfg-1",
            },
        )
        ref = store.put_version("IT-FIN-011", UploadReservation("in-cfg", "u-cfg"), data, sha)
        stub.assert_no_pending_responses()
    assert ref == VersionRef("store://original/IT-FIN-011.md", "ver-cfg-kms")

    # kms_key_id 미설정 시 SSE-KMS 인자를 보내지 않는다.
    plain_client = _stub_client()
    monkeypatch.setattr(s3_adapter, "make_s3_client", lambda _cfg, *, max_attempts=None, key=None: plain_client)
    plain_store = build_original_store(Config(database_url="postgresql://unused/x", raw_bucket="raw", kms_key_id=None))
    assert plain_store.storage._encryption == {}
    with Stubber(plain_client) as stub:
        stub.add_response(
            "put_object",
            {"VersionId": "ver-cfg-plain"},
            {
                "Bucket": "raw",
                "Key": "IT-FIN-012.md",
                "Body": ANY,
                "ContentType": "text/markdown; charset=utf-8",
                "ChecksumSHA256": _b64(sha),
                "Metadata": {"intake_id": "in-plain", "uploaded_by": "u-plain"},
            },
        )
        plain_store.put_version("IT-FIN-012", UploadReservation("in-plain", "u-plain"), data, sha)
        stub.assert_no_pending_responses()


DAYS, OLD = {"Expiration": {"Days": 3}}, {"NoncurrentVersionExpiration": {"NoncurrentDays": 1}}


@pytest.mark.parametrize("versioning, rules, expires", [
    (None, [], False),
    (None, [DAYS], True),
    (None, [DAYS | {"Filter": {"Prefix": ""}}], True),
    (None, [DAYS | {"Filter": {"Prefix": "swap/"}}], False),  # 버킷의 일부에만 걸림
    (None, [DAYS | {"Prefix": "swap/"}], False),
    (None, [DAYS | {"Filter": {"Tag": {"Key": "a", "Value": "b"}}}], False),
    (None, [DAYS | {"Status": "Disabled"}], False),
    ("Enabled", [DAYS], False),  # 지운 표시만 붙고 지난 판이 남음
    ("Suspended", [DAYS], False),
    ("Enabled", [OLD], False),
    ("Enabled", [DAYS | OLD], True),
    ("Enabled", [DAYS, OLD], True),
    ("Suspended", [DAYS, OLD], True),
    ("Enabled", [DAYS, OLD | {"Status": "Disabled"}], False),
])
def test_s3_expires_only_when_the_whole_bucket_is_really_emptied(versioning, rules, expires):
    client = _stub_client()
    with Stubber(client) as stub:
        if rules:
            stub.add_response("get_bucket_lifecycle_configuration", {"Rules": [{"ID": str(n), "Status": "Enabled"} | r for n, r in enumerate(rules)]})
        else:
            stub.add_client_error("get_bucket_lifecycle_configuration", "NoSuchLifecycleConfiguration", http_status_code=404)
        stub.add_response("get_bucket_versioning", {"Status": versioning} if versioning else {})
        assert S3Storage(client, "swap").supports("expire") is expires


def test_s3_original_put_without_version_id_raises_runtime_error():
    client = _stub_client()
    store = OriginalStore(S3Storage(client, "raw"))
    data = b"body"
    with Stubber(client) as stub:
        stub.add_response("put_object", {}, None)
        with pytest.raises(RuntimeError, match="판 ID"):
            store.put_version("IT-FIN-010", UploadReservation("in-1", "u-1"), data, _sha(data))


def test_s3_original_has_version_uses_pinned_head_object_and_maps_404_and_errors():
    client = _stub_client()
    store = OriginalStore(S3Storage(client, "raw"))
    with Stubber(client) as stub:
        stub.add_response(
            "head_object",
            {"VersionId": "ver-1"},
            {"Bucket": "raw", "Key": "IT-FIN-010.md", "VersionId": "ver-1"},
        )
        assert store.has_version("IT-FIN-010", "ver-1") is True
        stub.add_client_error(
            "head_object",
            service_error_code="404",
            http_status_code=404,
            expected_params={"Bucket": "raw", "Key": "IT-FIN-010.md", "VersionId": "ver-missing"},
        )
        stub.add_response("list_object_versions", {}, {"Bucket": "raw", "Prefix": "IT-FIN-010.md"})  # 이관한 판인지 봄
        assert store.has_version("IT-FIN-010", "ver-missing") is False
        stub.add_client_error(
            "head_object",
            service_error_code="AccessDenied",
            http_status_code=403,
            expected_params={"Bucket": "raw", "Key": "IT-FIN-010.md", "VersionId": "ver-denied"},
        )
        with pytest.raises(StorageAccessError) as denied:
            store.has_version("IT-FIN-010", "ver-denied")
        assert denied.value.kind == "access" and denied.value.cause_name in ("ClientError", "AccessDenied")
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("head", [{}, {"VersionId": "ver-other"}, {"VersionId": "null"}], ids=["missing", "other", "null"])
def test_s3_original_has_version_unconfirmed_answer_is_transient_not_absent(head):
    """200 인데 물은 판이라고 답하지 않으면 있는지 모르는 것이다. '없음'(False)으로 돌려주지 않는다."""
    client = _stub_client()
    store = OriginalStore(S3Storage(client, "raw"))
    with Stubber(client) as stub:
        stub.add_response("head_object", head, {"Bucket": "raw", "Key": "IT-FIN-010.md", "VersionId": "ver-1"})
        with pytest.raises(StorageTransientError):
            store.has_version("IT-FIN-010", "ver-1")


@pytest.mark.parametrize("head", [{}, {"VersionId": "ver-other"}], ids=["missing", "other"])
def test_worker_retries_new_version_when_head_does_not_confirm_the_finished_one(head):
    """끝난 v1 이 목록에 없고 HEAD 가 확인해 주지 않으면 새 v2 를 건너뛰지 않고 재시도하고, 목록이 돌아오면 지나간다."""
    import asyncio

    from rag_pipeline.worker import Claimed, JobError, Worker

    store, _, hide, _ = _make_original("s3")
    client, doc_id, body2 = store.storage.client, "IT-FIN-LAG", b"# v2\n"
    v1 = store.put_version(doc_id, UploadReservation("in-1", "actor-1"), b"# v1\n", _sha(b"# v1\n"))
    v2 = store.put_version(doc_id, UploadReservation("in-2", "actor-1"), body2, _sha(body2))

    class FakeConn:
        async def fetch(self, sql, *args):
            return [{"object_version_id": v1.version_id, "purged": False, "accepted_at": None}]

    job = Claimed(uuid.uuid4(), doc_id, 0, "trace", uuid.uuid4(), v2.uri, v2.version_id, _sha(body2), uuid.uuid4())
    worker = Worker(pool=None, original_store=store, embedder=None, tok=None)

    hide(doc_id, v1.version_id)
    client.head_object = lambda **_: head
    with pytest.raises(JobError) as lagged:
        asyncio.run(worker._read(FakeConn(), job))
    assert lagged.value.code == "TEMP:STORE_READ"

    for entry in client.objects[("raw", original_key(doc_id))]:
        entry["listed"] = True
    _, order = asyncio.run(worker._read(FakeConn(), job))
    assert order == [v2.version_id, v1.version_id]
    assert asyncio.run(worker._superseded(FakeConn(), job, order)) is False


@pytest.mark.parametrize("code, status, retries, exc_type, definitive", [
    ("AccessDenied", 403, 0, StorageAccessError, True),
    ("InvalidArgument", 400, 0, StorageRequestError, True),
    ("AccessDenied", 403, 1, StorageAccessError, False),
    ("RequestTimeout", 400, 0, StorageRequestError, False),
    ("SlowDown", 429, 0, StorageRequestError, False),
    ("RequestTimeoutException", 408, 0, StorageRequestError, False),
    ("InternalError", 500, 0, StorageTransientError, False),
])
def test_s3_put_definitive_vs_ambiguous_failure_classification(code, status, retries, exc_type, definitive):
    class FailingClient:
        def put_object(self, **_kwargs):
            raise ClientError(
                {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status, "RetryAttempts": retries}},
                "PutObject",
            )

    store = OriginalStore(S3Storage(FailingClient(), "raw"))
    with pytest.raises(exc_type) as caught:
        store.put_version("IT-FIN-010", UploadReservation("in-1", "u-1"), b"x", _sha(b"x"))
    assert caught.value.definitive_put_failure is definitive


class _BrokenBody:
    def __init__(self, err: Exception) -> None:
        self._err = err

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        raise self._err


@pytest.mark.parametrize("err", [
    ChecksumError(checksum_type="sha256", expected_checksum="a", actual_checksum="b"),
    FlexibleChecksumError(error_msg="mismatch"),
])
def test_s3_archive_checksum_stream_errors_raise_storage_content_error(err):
    class BrokenClient:
        def get_object(self, **_kwargs):
            return {"Body": _BrokenBody(err), "VersionId": "v1", "ContentLength": 1, "ChecksumSHA256": _b64(_sha(b"x"))}

    vid = uuid.uuid4()
    store = ArchiveStore(S3Storage(BrokenClient(), "archive"))
    with pytest.raises(StorageContentError, match="Archive checksum differs"):
        store.read_pinned(VersionRef(archive_uri(vid), "v1"), _sha(b"x"))


@pytest.mark.parametrize("err", [
    ChecksumError(checksum_type="sha256", expected_checksum="a", actual_checksum="b"),
    FlexibleChecksumError(error_msg="mismatch"),
])
def test_s3_original_checksum_stream_errors_raise_transient_for_retry(err):
    class BrokenClient:
        def get_object(self, **_kwargs):
            return {"Body": _BrokenBody(err)}

    store = OriginalStore(S3Storage(BrokenClient(), "raw"))
    with pytest.raises(StorageTransientError) as caught:
        store.read_version(VersionRef(original_uri("IT-FIN-010"), "v1"), _sha(b"x"))
    assert store_error_code(caught.value) == "TEMP:STORE_READ"
    assert store_error_code(TimeoutError("t")) == "TEMP:STORE_READ"


def test_archive_version_412_resolves_and_reads_once_outside_transaction(caplog):
    """P3-1(나): 412 경로에서 FOR UPDATE 트랜잭션 안은 PUT 만 수행하고, 판 ID 조회 · 본문 1회 읽기는 트랜잭션 밖에서 실행."""
    import asyncio
    import json
    from contextlib import asynccontextmanager

    from rag_pipeline import document_archive as archives

    vid = uuid.uuid4()
    doc_id = "IT-FIN-412"
    doc_version = "v1.0"
    chunks = [{"chunk_id": f"{doc_id}::{doc_version}::c001", "chunk_index": 1, "section_path": "제1조", "content": "본문"}]
    expected_bytes = json.dumps(
        {"version_id": str(vid), "doc_id": doc_id, "doc_version": doc_version, "chunks": chunks},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    expected_sha = _sha(expected_bytes)

    class FakeConn:
        def __init__(self) -> None:
            self.in_tx = False
            self.tx_count = 0
            self.updates: list[tuple] = []

        @asynccontextmanager
        async def transaction(self):
            self.in_tx = True
            self.tx_count += 1
            try:
                yield
            finally:
                self.in_tx = False

        async def fetchval(self, sql, *args):
            return 1

        async def fetchrow(self, sql, *args):
            return {"version_id": vid, "doc_version": doc_version}

        async def fetch(self, sql, *args):
            return [] if sql == STORED_SQL else list(chunks)  # 보존 설정 행 없음 → 기본값

        async def execute(self, sql, *args):
            self.updates.append(args)

    client = _InMemoryS3Client()
    store = ArchiveStore(S3Storage(client, "archive"))
    # 이미 같은 내용의 보관 객체가 올라가 있는 412 상황 준비
    existing = store.put_once(vid, expected_bytes, expected_sha)
    assert existing is not None

    events: list[tuple[str, bool]] = []
    real_put, real_head, real_get = client.put_object, client.head_object, client.get_object
    conn = FakeConn()

    def spy_put(**kwargs):
        events.append(("put", conn.in_tx))
        return real_put(**kwargs)

    def spy_head(**kwargs):
        events.append(("head", conn.in_tx))
        return real_head(**kwargs)

    def spy_get(**kwargs):
        events.append(("get", conn.in_tx))
        return real_get(**kwargs)

    client.put_object = spy_put
    client.head_object = spy_head
    client.get_object = spy_get

    with caplog.at_level("WARNING"):
        asyncio.run(archives.archive_version(conn, store, doc_id, vid))

    assert events == [("put", True), ("head", False), ("get", False)]
    assert conn.tx_count == 2
    assert conn.updates == [(vid, existing.uri, existing.version_id, expected_sha)]
    assert not any(getattr(r, "event", None) == "archive.put_unknown" for r in caplog.records)

    # 412 뒤 기존 객체 내용이 다르면 트랜잭션 밖 read_pinned 에서 실패하고 archive.put_unknown 을 남기지 않는다.
    caplog.clear()
    client.objects[("archive", archive_key(vid))][-1]["Body"] = b'{"tampered":true}'
    conn2 = FakeConn()
    with caplog.at_level("WARNING"), pytest.raises(StorageContentError):
        asyncio.run(archives.archive_version(conn2, store, doc_id, vid))
    assert conn2.updates == []
    assert not any(getattr(r, "event", None) == "archive.put_unknown" for r in caplog.records)

    # 412 뒤 readback 중 일시 오류도 이미 PUT 412 가 확정되었으므로 archive.put_unknown 을 남기지 않는다.
    caplog.clear()
    client.fail["get"] = ClientError(
        {"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
        "GetObject",
    )
    conn3 = FakeConn()
    with caplog.at_level("WARNING"), pytest.raises(StorageTransientError):
        asyncio.run(archives.archive_version(conn3, store, doc_id, vid))
    assert conn3.updates == []
    assert not any(getattr(r, "event", None) == "archive.put_unknown" for r in caplog.records)


def test_storage_errors_preserve_original_cause_name_for_operational_logs(caplog, monkeypatch):
    """P3-1(다): S3 어댑터가 감싼 예외는 원래 예외 이름(ClientError·EndpointConnectionError·ReadTimeoutError·ValueError)을 로그 code 로 유지."""
    import asyncio
    from contextlib import asynccontextmanager

    from botocore.exceptions import EndpointConnectionError, ReadTimeoutError

    from rag_pipeline import chunk_history_migrate, document_archive as archives, reconcile
    from rag_pipeline.storage import storage_error_name

    assert storage_error_name(TimeoutError("t")) == "TimeoutError"
    assert storage_error_name(StorageTransientError("plain")) == "StorageTransientError"

    # 1) S3 어댑터 원인 이름 보존 확인
    for raw_exc, expected_type, expected_name in (
        (
            ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject"),
            StorageNotFoundError,
            "ClientError",
        ),
        (
            EndpointConnectionError(endpoint_url="http://127.0.0.1:9000"),
            StorageTransientError,
            "EndpointConnectionError",
        ),
        (
            ReadTimeoutError(endpoint_url="http://127.0.0.1:9000"),
            StorageTransientError,
            "ReadTimeoutError",
        ),
    ):
        client = _InMemoryS3Client()
        client.fail["get"] = raw_exc
        store = OriginalStore(S3Storage(client, "raw"))
        with pytest.raises(expected_type) as caught:
            store.read_version(VersionRef(original_uri("IT-FIN-001"), "v1"), _sha(b"x"))
        assert caught.value.cause_name == expected_name
        assert storage_error_name(caught.value) == expected_name

    # 내용 불일치(ValueError 하위)도 S3 어댑터는 원래 ValueError 이름을 유지한다.
    client_v = _InMemoryS3Client()
    orig_store = OriginalStore(S3Storage(client_v, "raw"))
    ref = orig_store.put_version("IT-FIN-001", UploadReservation("in-1", "u-1"), b"abc", _sha(b"abc"))
    with pytest.raises(StorageContentError) as content_err:
        orig_store.read_version(ref, "0" * 64)
    assert storage_error_name(content_err.value) == "ValueError"

    # 2) reconcile · document_archive · chunk_history_migrate 로그 code 에 원래 예외 이름이 남는다.
    class FakeReconcileConn:
        async def fetchval(self, sql, *args):
            return True

        async def execute(self, sql, *args):
            return None

        async def fetch(self, sql, *args):
            return [{"job_id": uuid.uuid4()}]

        async def fetchrow(self, sql, *args):
            return {
                "job_id": args[0],
                "doc_lineage_key": "IT-FIN-001",
                "trace_id": "t-1",
                "reservation_intake_id": uuid.uuid4(),
                "reservation_uploaded_by": uuid.uuid4(),
                "reservation_bytes": 3,
                "reservation_sha256": _sha(b"abc"),
                "reservation_put_started_at": None,
                "reservation_warnings": [],
                "reservation_requires_review": False,
                "reservation_source_format": "md",
                "reservation_source_type": "official_policy",
            }

        def is_closed(self):
            return False

    class FakePool:
        @asynccontextmanager
        async def acquire(self):
            yield FakeReconcileConn()

    failing_orig_client = _InMemoryS3Client()
    failing_orig_client.fail["list"] = EndpointConnectionError(endpoint_url="http://127.0.0.1:9000")
    caplog.clear()
    with caplog.at_level("WARNING"):
        asyncio.run(reconcile.reconcile_reservations(FakePool(), OriginalStore(S3Storage(failing_orig_client, "raw"))))
    assert any(
        getattr(r, "event", None) == "ingest.reconcile_unverified" and getattr(r, "code", None) == "EndpointConnectionError"
        for r in caplog.records
    )

    vid = uuid.uuid4()

    class FakeArchiveConn:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetchval(self, sql, *args):
            return 1

        async def fetchrow(self, sql, *args):
            return {"version_id": vid, "doc_version": "v1.0"}

        async def fetch(self, sql, *args):
            if sql == STORED_SQL:
                return []  # 보존 설정 행 없음 → 기본값
            if "ARCHIVE_CANDIDATES" in sql or "document_version v" in sql:
                return [{"version_id": vid, "doc_version": "v1.0"}]
            return [{"chunk_id": "IT-FIN-001::v1.0::c001", "chunk_index": 1, "section_path": "제1조", "content": "본문"}]

        def is_closed(self):
            return False

        def is_in_transaction(self):
            return False

    failing_arch_client = _InMemoryS3Client()
    failing_arch_client.fail["put"] = ReadTimeoutError(endpoint_url="http://127.0.0.1:9000")
    caplog.clear()
    with caplog.at_level("WARNING"):
        asyncio.run(archives.archive_document(FakeArchiveConn(), ArchiveStore(S3Storage(failing_arch_client, "archive")), "IT-FIN-001"))
    assert any(
        getattr(r, "event", None) == "archive.json_failed" and getattr(r, "code", None) == "ReadTimeoutError"
        for r in caplog.records
    )

    # chunk_history_migrate 의 보관본 읽기 실패도 원래 예외 이름을 기록한다(같은 결함 점검).
    class FakeMigrateConn:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetch(self, sql, *args):
            if "FROM document ORDER BY" in sql:
                return [{"doc_id": "IT-FIN-001"}]
            if "FROM document_version v" in sql:
                return [{
                    "version_id": vid,
                    "doc_version": "v1.0",
                    "raw_markdown": "---\ndoc_id: IT-FIN-001\ntitle: 시험\n---\n본문\n",
                    "pii_purged_at": None,
                    "chunk_archive_uri": archive_uri(vid),
                    "chunk_archive_version_id": "ver-1",
                    "chunk_archive_sha256": _sha(b"{}"),
                }]
            return []

        async def fetchrow(self, sql, *args):  # 저장한 쪼개기 설정이 없음
            return {"saved": None, "has_chunks": True}

        async def fetchval(self, sql, *args):
            return 0

        async def execute(self, sql, *args):
            return None

        def is_closed(self):
            return False

        def is_in_transaction(self):
            return False

    async def no_demote(_conn, _doc_id, *, dry_run=False):
        return 0, 0

    monkeypatch.setattr(chunk_history_migrate, "demote_noncurrent_document_chunks", no_demote)
    failing_mig_client = _InMemoryS3Client()
    failing_mig_client.fail["get"] = ClientError(
        {"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
        "GetObject",
    )
    caplog.clear()
    with caplog.at_level("WARNING"):
        report = asyncio.run(
            chunk_history_migrate.migrate_chunk_history(
                FakeMigrateConn(),
                archive_store=ArchiveStore(S3Storage(failing_mig_client, "archive")),
                dry_run=False,
            )
        )
    assert report.failed == 1 and report.failures[0]["error"] == "ClientError"
    assert any(
        getattr(r, "event", None) == "chunk_history.migrate_prepare_failed" and getattr(r, "code", None) == "ClientError"
        for r in caplog.records
    )


# --- LawRawStore(법령 원본) -------------------------------------------------------------------------------------

@pytest.mark.parametrize("backend", ["memory", "s3"])
def test_law_raw_is_written_once(backend):
    store = MemoryLawRawStore() if backend == "memory" else LawRawStore(S3Storage(_InMemoryS3Client(), "law"))
    key = law_raw_key("LAW-API-001872", "20261208-285279", "json")
    assert key == "law/LAW-API-001872/20261208-285279.json"
    assert store.put_once(key, b"one") == f"store://law/{key}"
    assert store.put_once(key, b"one") == f"store://law/{key}"  # 끊긴 뒤 다시 해도 같은 글이면 그 주소
    assert store.put_once(key, b"two") is None
    assert store.put_once(key, b"one") == f"store://law/{key}"  # 앞의 글이 그대로 있음


def test_law_raw_keeps_type_and_encryption():
    client = _stub_client()
    with Stubber(client) as stub:
        stub.add_response("put_object", {"VersionId": "v1"}, {
            "Bucket": "law", "Key": "law/a/1.xml", "Body": b"x", "ContentType": "application/xml; charset=utf-8",
            "ChecksumSHA256": _b64(_sha(b"x")), "IfNoneMatch": "*", "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": "key-1"})
        assert LawRawStore(S3Storage(client, "law", kms_key_id="key-1")).put_once("law/a/1.xml", b"x") == "store://law/law/a/1.xml"


@pytest.mark.parametrize("operation", ["put", "get"])
def test_law_raw_translates_errors(operation):
    client = _InMemoryS3Client()
    store = LawRawStore(S3Storage(client, "law"))
    store.put_once("law/a/1.json", b"one")
    client.fail[operation] = EndpointConnectionError(endpoint_url="http://x")
    with pytest.raises(StorageTransientError):
        store.put_once("law/a/1.json", b"two")


@pytest.mark.parametrize("key, sent", [("key-1", {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": "key-1"}), (None, {})])
def test_archived_chunks_are_stored_with_the_same_key_as_the_original(monkeypatch, key, sent):
    """S3 는 SSE-KMS(요구사항 명세 v2.0 의 인프라 줄). 지난 판 조각도 원본과 같은 키, 키가 없으면 인자를 보내지 않음."""
    from rag_pipeline.config import Config
    from rag_pipeline.storage import build_archive_store
    from rag_pipeline.storage import s3 as s3_adapter

    client = _stub_client()
    monkeypatch.setattr(s3_adapter, "make_s3_client", lambda _cfg, *, max_attempts=None, key=None: client)
    store = build_archive_store(Config("postgresql://unused/x", "raw", kms_key_id=key, chunk_archive_bucket="archive"))
    with Stubber(client) as stub:
        stub.add_response("put_object", {"VersionId": "v1"}, {
            "Bucket": "archive", "Key": archive_key("ver-1"), "Body": b"{}", "ContentType": "application/json",
            "ChecksumSHA256": _b64(_sha(b"{}")), "IfNoneMatch": "*", **sent})
        assert store.put_once("ver-1", b"{}", _sha(b"{}")) == VersionRef(archive_uri("ver-1"), "v1")
