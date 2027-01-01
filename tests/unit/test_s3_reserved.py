"""원천 예약 대조(OriginalStore.find_reserved)와 보관본 읽기(ArchiveStore.read_pinned)의 갈래별 결과 — 연결 없는 가짜 클라이언트.
앞 조건이 거짓이면 본문을 읽지 않는지(단락)와 시간 제한 갈래까지 봄."""
import hashlib
import io
from types import SimpleNamespace

import pytest

from rag_pipeline.storage import ArchiveStore, OriginalStore, S3Storage
from rag_pipeline.storage.address import original_key, original_uri
from rag_pipeline.storage.ports import StorageContentError, StorageTransientError, UploadReservation, VersionRef
from rag_pipeline.storage.s3 import _checksum_b64

DATA = b"# body\n"
SHA = hashlib.sha256(DATA).hexdigest()
META = {"intake_id": "i-1", "uploaded_by": "u-1"}
RES = UploadReservation("i-1", "u-1", len(DATA), SHA)
KEY = original_key("doc")
AMBIGUOUS = "Reserved object identity, size or checksum differs"


class _Unreadable(io.BytesIO):
    def read(self, *_):
        raise AssertionError("본문을 읽음")


class _Fake:
    """판마다 (head 응답, get_object 응답, 본문) 을 돌려줌."""

    def __init__(self, listing, objects):
        self.listing, self.objects = listing, objects

    def get_paginator(self, _name):
        return self

    def paginate(self, **_):
        return [{"Versions": self.listing}]

    def head_object(self, VersionId, **_):
        return self.objects[VersionId][0]

    def get_object(self, VersionId, **_):
        _, got, body = self.objects[VersionId]
        return {**got, "Body": body}


def _obj(vid, *, head=None, got=None, body=None):
    head = {"VersionId": vid, "Metadata": dict(META), "ContentLength": len(DATA), **(head or {})}
    got = {"VersionId": vid, "Metadata": dict(META), "ContentLength": len(DATA), **(got or {})}
    return head, got, body if body is not None else io.BytesIO(DATA)


def _store(*objects, extra=()):
    listing = [{"Key": KEY, "VersionId": o[0]["VersionId"], "LastModified": 1} for o in objects] + list(extra)
    return OriginalStore(S3Storage(_Fake(listing, {o[0]["VersionId"]: o for o in objects}), "raw"))


def test_newest_full_match_is_returned_and_other_keys_are_ignored():
    store = _store(_obj("v2"), _obj("v1"), extra=[{"Key": KEY + ".bak", "VersionId": "x"}])
    assert store.find_reserved("doc", RES) == VersionRef(original_uri("doc"), "v2")


def test_other_intake_is_skipped_without_reading_the_body():
    store = _store(_obj("v1", head={"Metadata": {**META, "intake_id": "i-2"}}, body=_Unreadable()))
    assert store.find_reserved("doc", RES) is None


@pytest.mark.parametrize("reservation, head", [
    (RES, {"Metadata": {**META, "uploaded_by": "u-2"}}),
    (UploadReservation("i-1", "u-1", None, SHA), {}),
    (RES, {"ContentLength": len(DATA) + 1}),
], ids=["uploader", "size-none", "head-length"])
def test_head_mismatch_is_ambiguous_without_reading_the_object(reservation, head):
    store = _store(_obj("v1", head=head, body=_Unreadable()))
    with pytest.raises(StorageContentError, match=AMBIGUOUS):
        store.find_reserved("doc", reservation)


@pytest.mark.parametrize("got", [
    {"Metadata": {**META, "extra": "x"}},
    {"ContentLength": len(DATA) + 1},
], ids=["metadata", "length"])
def test_object_mismatch_is_ambiguous_without_reading_the_body(got):
    store = _store(_obj("v1", got=got, body=_Unreadable()))
    with pytest.raises(StorageContentError, match=AMBIGUOUS):
        store.find_reserved("doc", RES)


@pytest.mark.parametrize("reservation, body", [
    (UploadReservation("i-1", "u-1", len(DATA), "0" * 64), io.BytesIO(DATA)),
    (UploadReservation("i-1", "u-1", len(DATA), None), _Unreadable()),
    (RES, io.BytesIO(DATA[:-1] + b"?")),
], ids=["sha", "sha-none", "body"])
def test_body_mismatch_is_ambiguous(reservation, body):
    store = _store(_obj("v1", body=body))
    with pytest.raises(StorageContentError, match=AMBIGUOUS):
        store.find_reserved("doc", reservation)


def test_one_ambiguous_version_fails_even_when_another_matches():
    store = _store(_obj("v2"), _obj("v1", head={"Metadata": {**META, "uploaded_by": "u-2"}}))
    with pytest.raises(StorageContentError, match=AMBIGUOUS):
        store.find_reserved("doc", RES)


@pytest.mark.parametrize("vid, head, message", [
    ("null", {}, "Unverifiable object version"),
    ("", {}, "Unverifiable object version"),
])
def test_unverifiable_listing_raises(vid, head, message):
    store = OriginalStore(S3Storage(_Fake([{"Key": KEY, "VersionId": vid}], {vid: _obj(vid, head=head)}), "raw"))
    with pytest.raises(StorageContentError, match=message):
        store.find_reserved("doc", RES)


@pytest.mark.parametrize("answer", [{"VersionId": None}, {"VersionId": "null"}, {"VersionId": "v9"}], ids=["missing", "null", "other"])
@pytest.mark.parametrize("method", ["head", "got"])
def test_an_answer_about_another_version_is_unknown_and_nothing_is_read(method, answer):
    """판을 적어 물은 HEAD · GET 이 그 판이라고 답하지 않으면 '없음'도 '다른 내용'도 아니고 모르는 것."""
    asks = {"head": lambda store: store.has_version("doc", "v1"), "got": lambda store: store.read_version(VersionRef(original_uri("doc"), "v1"), SHA)}
    for ask in (asks[method], lambda store: store.find_reserved("doc", RES)):
        fake = _Fake([{"Key": KEY, "VersionId": "v1"}], {"v1": _obj("v1", **{method: answer}, body=_Unreadable())})
        with pytest.raises(StorageTransientError):
            ask(OriginalStore(S3Storage(fake, "raw")))


@pytest.mark.parametrize("version", [None, "null", "v9"], ids=["missing", "null", "other"])
def test_remove_deletes_nothing_when_the_version_is_not_confirmed(version):
    """지우는 것은 물은 판뿐. 저장소가 다른 번호를 답하면 그 번호를 지우지 않음."""
    deleted = []
    store = OriginalStore(S3Storage(_Fake([], {"v1": _obj("v1", head={"VersionId": version})}), "raw"))
    with pytest.raises(StorageTransientError):
        store.remove("doc", "v1", SimpleNamespace(delete=deleted.extend))
    assert deleted == []


@pytest.mark.parametrize("listing", [[], [{"Key": KEY + ".bak", "VersionId": "x"}]], ids=["after-page", "per-item"])
def test_elapsed_deadline_stops_listing(listing):
    store = OriginalStore(S3Storage(_Fake(listing, {}), "raw"))
    with pytest.raises(TimeoutError, match="Reservation comparison timed out"):
        store.find_reserved("doc", RES, deadline=0)


def test_versions_lists_without_deadline():
    store = _store(_obj("v1"))
    assert store.versions("doc") == ["v1"]


class _Archive:
    def __init__(self, result):
        self.result = result

    def get_object(self, **_):
        return {**self.result, "Body": io.BytesIO(DATA)}


GOOD = {"VersionId": "v1", "ContentLength": len(DATA), "ChecksumSHA256": _checksum_b64(SHA)}
REF = VersionRef("s3://archive/doc.json", "v1")


def test_read_pinned_returns_matching_data():
    assert ArchiveStore(S3Storage(_Archive(GOOD), "archive")).read_pinned(REF, SHA) == DATA


@pytest.mark.parametrize("version", [None, "null", "v2"], ids=["no-version", "null", "other-version"])
def test_read_pinned_does_not_take_an_unconfirmed_version(version):
    with pytest.raises(StorageTransientError):
        ArchiveStore(S3Storage(_Archive({**GOOD, "VersionId": version}), "archive")).read_pinned(REF, SHA)


@pytest.mark.parametrize("result, sha", [
    (GOOD, "0" * 64),
    ({**GOOD, "ContentLength": 1}, SHA),
    ({**GOOD, "ChecksumSHA256": "x"}, SHA),
], ids=["sha", "length", "checksum"])
def test_read_pinned_rejects_length_or_checksum_mismatch(result, sha):
    with pytest.raises(StorageContentError, match="Archive object identity or checksum differs"):
        ArchiveStore(S3Storage(_Archive(result), "archive")).read_pinned(REF, sha)
