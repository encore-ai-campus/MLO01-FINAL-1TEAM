"""문서의 지금 상태(apps/rag_stream/doc_state.py): 줄이 어떤 순서로 오든, 두 번 오든 같음."""
import itertools

import pytest

from rag_stream import doc_state


def at(minute):
    return f"2026-12-27T00:{minute:02}:00.000000Z"


def version(vid, status, lsn, *, op="c", created=0, intake="i-1", pinned=None):
    return ("document_version", op, lsn, 1_798_329_600_000 + lsn, {
        "version_id": vid, "version_status": status, "created_at": at(created), "source_intake_id": intake, "chunk_archive_sha256": pinned})


def intake(iid, minute, via="upload", kind="ingest"):
    return ("document_intake", "c", minute, 0, {"intake_id": iid, "via": via, "kind": kind, "created_at": at(minute), "trace_id": f"t-{iid}"})


def result(jid, minute, outcome="done", code=None):
    return ("pipeline_job_result", "c", minute, 0, {"job_id": jid, "outcome": outcome, "result_code": code, "finished_at": at(minute), "trace_id": f"t-{jid}"})


def state(changes):
    held = {}
    for change in changes:
        held = doc_state.add(held, *change)
    return doc_state.row(held)


STORY = [intake("i-1", 1), version("v1", "pending_review", 2, created=2), result("j-1", 3), version("v1", "active", 4, op="u", created=2),
         intake("i-2", 5), version("v2", "pending_review", 6, created=6, intake="i-2"), result("j-2", 7)]


def test_a_new_version_waiting_for_review_shows_next_to_the_published_one():
    now = state(STORY)
    assert (now["latest_stage"], now["current_version_id"], now["latest_intake_id"], now["latest_job_id"]) == ("pending_review", "v1", "i-2", "j-2")
    assert (now["origin_type"], now["latest_outcome"], now["last_trace_id"], now["archive_pinned"]) == ("upload", "done", "t-j-2", False)


def test_order_and_repeats_do_not_matter():
    expected = state(STORY)
    for order in itertools.permutations(STORY):
        assert state(order) == expected
    assert state(STORY + STORY[::-1]) == expected


@pytest.mark.parametrize("changes, stage, outcome", [
    ([intake("i", 1)], "received", "none"),
    ([intake("i", 1), result("j", 2, "failed", "DATA:X")], "finished", "failed"),
    ([intake("i", 1), result("j", 2, "failed"), intake("i2", 3)], "received", "failed"),
    ([version("v", "rejected", 1)], "rejected", "none"),
    ([version("v", "rejected", 1), version("w", "archived", 2)], "retired", "none"),
    ([version("v", "active", 1), intake("i", 1), result("j", 2, "failed")], "published", "failed"),
])
def test_stages(changes, stage, outcome):
    now = state(changes)
    assert (now["latest_stage"], now["latest_outcome"]) == (stage, outcome)


def test_a_pack_document_stays_a_pack_document_after_a_later_upload():
    pack = version("v0", "active", 1, created=0, intake=None)
    assert state([pack])["origin_type"] == "seed_or_pack"
    assert state([pack, intake("i", 5), version("v1", "active", 6, created=6, intake="i")])["origin_type"] == "seed_or_pack"
    assert state([intake("i", 0, "reconcile"), version("v1", "active", 6, created=6, intake="i")])["origin_type"] == "reconcile"


def test_what_is_not_a_document_has_no_row():
    assert state([result("j", 1, "abandoned")]) is None
    assert state([intake("i", 1, kind="delete")]) is None


def test_reading_the_snapshot_again_does_not_move_the_time_back():
    down = [version("v", "active", 1), version("v", "archived", 9, op="u")]
    assert state(down + [version("v", "archived", 20, op="r")]) == state(down)
    # 끊긴 사이에 내림: 언제인지는 몰라 스냅샷을 읽은 때
    assert state(down[:1] + [version("v", "archived", 20, op="r")])["updated_at"] == "2026-12-27T00:00:00.020000Z"


def test_a_kept_copy_and_the_time_of_a_change():
    now = state([version("v", "active", 1), version("v", "archived", 9, op="u", pinned="sha")])
    assert now["archive_pinned"] and now["updated_at"] == "2026-12-27T00:00:00.009000Z"


@pytest.mark.parametrize("status", ["active", "archived"])
def test_the_time_stays_when_only_other_columns_of_a_version_change(status):
    """퇴사자 폐기와 보관 고정은 판의 상태를 바꾸지 않음(history.sql 과 같은 규칙)."""
    before = [version("v", "pending_review", 1), version("v", status, 9, op="u")]
    after = state(before + [version("v", status, 20, op="u", pinned="sha")])
    assert after == state(before) | {"archive_pinned": True}


def test_exact_second_timestamp_orders_before_fractional_seconds():
    """Debezium 정각 초(`...Z`)와 소수점 시각(`....200000Z`)을 올바른 시간 순으로 비교함."""
    inc = ("document_intake", "c", 1, 0, {"intake_id": "i-1", "via": "upload", "kind": "ingest",
                                          "created_at": "2026-12-27T00:01:00Z", "trace_id": "t-1"})
    res = ("pipeline_job_result", "c", 2, 0, {"job_id": "j-1", "outcome": "failed", "result_code": "DATA:X",
                                              "finished_at": "2026-12-27T00:01:00.200000Z", "trace_id": "t-1"})
    now = state([inc, res])
    assert now["latest_stage"] == "finished" and now["updated_at"] == "2026-12-27T00:01:00.200000Z"
