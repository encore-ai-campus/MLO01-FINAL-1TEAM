"""밖에서 지워진 원본의 문서를 내릴지 정하는 규칙(`original_reconcile.judge`): 잘못 내리지 않는 쪽으로."""
import uuid
from dataclasses import replace

import pytest

from rag_pipeline.original_reconcile import Memory, Missing, Survey, _gone_version, judge
from rag_shared.policy_settings.original_reconcile import DEFAULT_ORIGINAL_RECONCILE

MINUTE = 60.0
GAP = 15 * MINUTE


def gone(name, marker=None, original="v1") -> Missing:
    return Missing(name, uuid.uuid5(uuid.NAMESPACE_URL, name), original, "official_policy", marker)


def look(*missing, now=0.0, compared=100, unsure=0, lately=0) -> Survey:
    return Survey(now, compared, tuple(missing), unsure, (), (), lately)


def policy(**changes):
    return DEFAULT_ORIGINAL_RECONCILE.model_copy(update=changes)


def names(rows) -> list[str]:
    return [m.doc_id for m in rows]


def test_a_delete_marker_closes_at_once():
    verdict = judge(look(gone("a", "m1"), gone("b")), {}, policy(), GAP)
    assert names(verdict.close) == ["a"] and verdict.held == () and list(verdict.since) == ["b"]


def walk(times, *, missing=lambda at: (gone("a"),), **kw):
    """`times`(분)마다 한 바퀴. 내린 때들."""
    memory, closed = {}, []
    for at in times:
        verdict = judge(look(*missing(at), now=at * MINUTE, **kw), memory, policy(), GAP)
        memory = verdict.since
        closed += [at] * bool(verdict.close)
    return closed[:1]


@pytest.mark.parametrize("times, closed", [
    (range(0, 60, 5), [30]),                                 # 온전한 주기마다 없음
    ([0, 5, 10, 25, 30], [30]),                              # 두 주기를 거름: 15분 안
    ([0, 5, 22, 27, 32, 37, 42, 47, 52], [52]),              # 워커가 17분 쉼: 22분부터 다시
    ([0, 60], []),                                           # 한 시간 쉬었다 돎: 첫 주기에 내리지 않음
])
def test_without_a_trace_it_has_to_stay_away_for_the_whole_time(times, closed):
    assert walk(times) == closed


def test_a_file_that_comes_back_or_changes_starts_over():
    assert walk(range(0, 60, 5), missing=lambda at: () if at == 25 else (gone("a"),)) == []
    assert walk(range(0, 60, 5), missing=lambda at: (gone("a", original="v1" if at < 25 else "v2"),)) == [55]


def test_a_short_listing_counts_nothing_without_a_trace():
    before = {"a": ["v1", 0.0, 40 * MINUTE]}
    verdict = judge(look(gone("a"), gone("b", "m1"), now=41 * MINUTE, unsure=1), before, policy(), GAP)
    assert names(verdict.close) == ["b"] and verdict.since == before


@pytest.mark.parametrize("missing, compared, lately, changes, held", [
    (5, 100, 0, {}, False), (6, 100, 0, {}, True), (3, 100, 3, {}, True), (3, 100, 2, {}, False),
    (4, 10, 0, {"max_removed": 100}, False), (5, 10, 0, {"max_removed": 100}, True),  # 견준 문서의 절반 이상
    (1, 1, 0, {"max_removed": 1000}, True), (1, 2, 0, {}, True), (1, 3, 0, {}, False),
])
def test_many_at_once_wait_for_a_person_even_with_markers(missing, compared, lately, changes, held):
    verdict = judge(look(*(gone(str(n), f"m{n}") for n in range(missing)), compared=compared, lately=lately), {}, policy(**changes), GAP)
    assert (len(verdict.close), len(verdict.held)) == ((0, missing) if held else (missing, 0))


def test_an_original_newer_than_everything_in_the_store_waits_for_a_person():
    late = replace(gone("a"), is_ahead=True)
    verdict = judge(look(late, gone("b"), now=60 * MINUTE), {name: ["v1", 0.0, 55 * MINUTE] for name in "ab"}, policy(), GAP)
    assert names(verdict.close) == ["b"] and verdict.held == (late,) and list(verdict.since) == ["b"]
    marked = replace(gone("a", "m1"), is_ahead=True)
    assert judge(look(marked), {}, policy(), GAP).close == (marked,)  # 표시는 지웠다는 흔적


def test_a_document_brought_back_has_to_be_seen_with_its_original_first():
    taken = replace(gone("a", "m1"), taken_at=100.0)
    for alive, counted in (({}, 0), ({"a": 90.0}, 0), ({"a": 110.0}, 1)):
        assert len(Memory({}, alive, {}).new_only(look(taken)).missing) == counted
    seen = replace(look(taken, now=200.0), alive=("b",), returned=(("c", "v1"),))
    assert Memory({}, {"a": 90.0, "gone": 1.0}, {}).alive_after(seen) == {"a": 90.0, "b": 200.0, "c": 200.0}


def test_switched_off_it_only_counts():
    verdict = judge(look(gone("a", "m1"), gone("b")), {}, policy(close_removed=False), GAP)
    assert verdict.close == () and names(verdict.held) == ["a"]


def test_the_receipt_says_which_removal_it_was():
    """같은 판이 돌아왔다 다시 없어지면 다른 지움. 이관한 긴 판 번호도 원장의 128자 안."""
    long = gone("a", original="가" * 128)
    first, again = (_gone_version(long, {"a": [long.original, at, at]}) for at in (1_800_000_000.5, 1_800_009_000.0))
    assert first != again and first.startswith("gone@1800000000@") and len(first) <= 128
    assert _gone_version(gone("a", "marker-1"), {}) == "marker-1"
