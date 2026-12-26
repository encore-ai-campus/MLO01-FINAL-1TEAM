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

    async def cycle(pool, store):
        observed.append((pool, store))

    monkeypatch.setattr(reconcile.asyncio, "sleep", tick)
    monkeypatch.setattr(reconcile, "reconcile_reservations", cycle)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(reconcile.watch_reservations("pool", "store"))
    assert observed == [300, ("pool", "store"), 300]


def test_slow_demote_watch_does_not_delay_reservation_watch(monkeypatch):
    """P2-1: E′ 내리기 대조가 오래 걸려도 독립 task 로 돌아 예약 대조 주기를 막지 않는다."""
    import asyncio

    from rag_pipeline import chunk_history, reconcile

    monkeypatch.setattr(reconcile, "RECONCILE_PERIOD_S", 0.01)
    monkeypatch.setattr(chunk_history, "RECONCILE_PERIOD_S", 0.01)

    async def run():
        demote_started = asyncio.Event()
        demote_finished = asyncio.Event()
        release_demote = asyncio.Event()
        three_reservation_ticks = asyncio.Event()
        reservation_runs = 0

        async def slow_demote(pool):
            demote_started.set()
            await release_demote.wait()
            demote_finished.set()
            return 1

        async def fast_reservations(pool, store):
            nonlocal reservation_runs
            reservation_runs += 1
            if reservation_runs >= 3:
                three_reservation_ticks.set()

        monkeypatch.setattr(chunk_history, "reconcile_noncurrent_chunks", slow_demote)
        monkeypatch.setattr(reconcile, "reconcile_reservations", fast_reservations)

        demote_task = asyncio.create_task(chunk_history.watch_noncurrent_chunks("pool"))
        reserve_task = asyncio.create_task(reconcile.watch_reservations("pool", "store"))
        try:
            await asyncio.wait_for(demote_started.wait(), 2.0)
            await asyncio.wait_for(three_reservation_ticks.wait(), 2.0)
            # 예약 대조가 3주기를 마칠 때까지 E′ 는 첫 주기에 머물러 있어도 서로 막지 않는다.
            assert reservation_runs >= 3
            assert not demote_finished.is_set()
            release_demote.set()
            await asyncio.wait_for(demote_finished.wait(), 2.0)
        finally:
            demote_task.cancel()
            reserve_task.cancel()
            await asyncio.gather(demote_task, reserve_task, return_exceptions=True)

    asyncio.run(run())


def test_reconcile_one_propagates_requires_review():
    """예약 대조 복구가 reservation_requires_review 값을 Job 및 감사 detail로 그대로 전달한다."""
    import asyncio
    from types import SimpleNamespace

    from rag_pipeline import reconcile
    from rag_pipeline.storage import VersionRef

    captured = []

    class FakeIntake:
        async def finalize_intake(self, job, source_type, detail, reason, *, via, expected):
            captured.append((job, source_type, detail, via))

    class FakeOriginalStore:
        def find_reserved(self, doc_id, reservation, *, deadline=None):
            return VersionRef(f"s3://raw/{doc_id}.md", "v-rec-1")

    store = FakeOriginalStore()
    for expected_flag, source_format in ((True, "pdf"), (False, "md")):
        row = {
            "job_id": "00000000-0000-4000-8000-000000000101",
            "doc_lineage_key": "IT-ENG-777",
            "trace_id": "trace-rec-1",
            "reservation_intake_id": "00000000-0000-4000-8000-000000000202",
            "reservation_uploaded_by": "00000000-0000-4000-8000-000000000303",
            "reservation_source_type": "ojt_guide",
            "reservation_warnings": [],
            "reservation_requires_review": expected_flag,
            "reservation_source_format": source_format,
            "reservation_sha256": "a" * 64,
            "reservation_bytes": 12,
            "reservation_put_started_at": SimpleNamespace(),
        }
        asyncio.run(reconcile._reconcile_one(FakeIntake(), store, row, "reconcile-cycle-1"))

    assert [j.requires_review for j, _, _, _ in captured] == [True, False]
    assert [d["requires_review"] for _, _, d, _ in captured] == [True, False]
    assert [(j.source_format, d["source_format"]) for j, _, d, _ in captured] == [("pdf", "pdf"), ("md", "md")]
    assert all(via == "reconcile" for _, _, _, via in captured)


def test_a_due_reservation_without_an_object_is_closed_at_once():
    """16차 회신 3절 #5: 10분이 지나 고른 예약의 원본이 S3 에 없으면 그 자리에서 포기. 저장을 시작했는지는 결과 코드로만 나눔."""
    import asyncio
    from datetime import datetime

    from rag_pipeline import reconcile
    from rag_shared.current_version import KST

    class Intake:
        closed = []

        async def abandon(self, job_id, doc_id, code, trace_id, *, expected):
            self.closed.append((doc_id, code, trace_id))

    class Empty:
        def find_reserved(self, doc_id, reservation, *, deadline=None):
            return None

    def look(started):
        row = {"job_id": "j", "doc_lineage_key": "IT-FIN-001", "trace_id": "adm-1", "reservation_intake_id": "i", "reservation_uploaded_by": "u",
               "reservation_sha256": "a" * 64, "reservation_bytes": 1, "reservation_put_started_at": started}
        asyncio.run(reconcile._reconcile_one(Intake(), Empty(), row, "cycle"))
        return Intake.closed.pop()
    assert look(datetime.now(KST)) == ("IT-FIN-001", "OPS:RAW_PUT_UNKNOWN", "adm-1")
    assert look(None) == ("IT-FIN-001", "OPS:RAW_PUT_NOT_STARTED", "adm-1")
