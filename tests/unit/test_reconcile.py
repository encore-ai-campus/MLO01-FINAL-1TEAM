"""일치 점검 비교(계획 D, 재설계 v0.6 2.4)."""
from rag_pipeline.reconcile import RawObject as O, Registered as R, diff_sources


def test_in_sync_finds_nothing():
    assert diff_sources([O("a.md", "v2"), O("b.md", "v1")],
                        [R("a.md", "v1"), R("b.md", "v1"), R("a.md", "v2")]) == ([], [])


def test_new_object_and_new_version_are_added():
    add, retire = diff_sources([O("a.md", "v2"), O("c.md", "v1")], [R("a.md", "v1")])
    assert add == [O("a.md", "v2"), O("c.md", "v1")] and retire == []


def test_object_deleted_from_bucket_is_retired_once():
    assert diff_sources([], [R("a.md", "v1")]) == ([], ["a.md"])
    assert diff_sources([], [R("a.md", "v1"), R("a.md", "v1", is_deleted=True)]) == ([], [])  # 이미 지움 요청함


def test_reappearing_after_delete_is_added_again():
    rows = [R("a.md", "v1"), R("a.md", None, is_deleted=True)]
    assert diff_sources([O("a.md", "v1")], rows) == ([O("a.md", "v1")], [])  # 지움 표시를 걷어 낸 같은 판
    assert diff_sources([O("a.md", "v2")], rows) == ([O("a.md", "v2")], [])  # 다시 올린 새 판
    assert diff_sources([O("a.md", "v2")], [*rows, R("a.md", "v2")]) == ([], [])  # 다시 등록한 뒤
    # 지움 행이 같은 판을 적어 두었어도(판이 같아도) 마지막 행이 지움이면 다시 나타난 것으로 봄
    assert diff_sources([O("a.md", "v1")], [R("a.md", "v1"), R("a.md", "v1", is_deleted=True)]) == ([O("a.md", "v1")], [])


def test_unversioned_store_compares_by_key():
    assert diff_sources([O("a.md", None)], [R("a.md", None)]) == ([], [])
    assert diff_sources([O("a.md", None)], []) == ([O("a.md", None)], [])


def test_current_version_back_to_an_older_registered_one_is_added():
    """버킷의 현재 판이 예전에 등록했던 판(v1)으로 돌아감(더 새 판 v2 가 지워짐) → 마지막 활성 판(v2)과 다르니 후보(#66 리뷰,
    백엔드 결정: PG 를 버킷에 다시 맞춤). 마지막 활성 판과 같으면 후보 아님."""
    rows = [R("a.md", "v1"), R("a.md", "v2")]
    assert diff_sources([O("a.md", "v1")], rows) == ([O("a.md", "v1")], [])
    assert diff_sources([O("a.md", "v2")], rows) == ([], [])
    assert diff_sources([O("a.md", "v2")], [*rows, R("a.md", "v1")]) == ([O("a.md", "v2")], [])  # 다시 맞춘 뒤 또 바뀜


def test_reservation_watch_runs_on_five_minute_ticks(monkeypatch):
    import asyncio

    import pytest
    from rag_pipeline import reconcile

    observed = []

    async def tick(seconds):
        observed.append(seconds)
        if len(observed) == 3:
            raise asyncio.CancelledError

    async def cycle(pool, s3, bucket):
        observed.append((pool, s3, bucket))

    monkeypatch.setattr(reconcile.asyncio, "sleep", tick)
    monkeypatch.setattr(reconcile, "reconcile_reservations", cycle)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(reconcile.watch_reservations("pool", "s3", "bucket"))
    assert observed == [300, ("pool", "s3", "bucket"), 300]
