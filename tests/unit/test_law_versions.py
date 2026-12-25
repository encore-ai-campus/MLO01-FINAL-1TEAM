"""판을 맞추는 규칙(rag_pipeline.law.versions). 날짜마다의 답은 통합 시험(test_law_sync)이 실제 DB 로 봄."""
from dataclasses import replace
from datetime import date, timedelta
from itertools import permutations
from uuid import uuid4

import pytest

from rag_pipeline.law.ports import Entry
from rag_pipeline.law.versions import LawRejected, Stored, last_used, refetch_from, settle, timeline, version_name


def _entry(day, serial, state="past", repeals=False, promulgated=None):
    effective = date.fromisoformat(day)
    return Entry(effective, date.fromisoformat(promulgated) if promulgated else effective, serial, state, repeals)


def _row(entry, digest="d", on=True, revision=1, searchable=True):
    return Stored(uuid4(), entry, revision, on, None, digest, searchable)


OLD = _entry("2026-10-08", 285279)
NOW = _entry("2026-12-10", 286771, "current")
NEXT = _entry("2027-06-10", 286771, "scheduled")


def test_first_time_starts_at_the_current_version():
    assert timeline([NEXT, OLD, NOW], None) == [NOW, NEXT]
    assert timeline([NEXT, OLD, NOW], OLD.effective) == [OLD, NOW, NEXT]


def test_same_day_keeps_the_last_promulgated_and_serials_compare_as_numbers():
    early = _entry("2027-01-01", 285279, "scheduled", promulgated="2026-04-07")
    late = _entry("2027-01-01", 9876, "scheduled", promulgated="2026-12-22")
    same = _entry("2027-01-01", 9875, "scheduled", promulgated="2026-12-22")
    for order in permutations([early, late, same, NOW]):
        assert timeline(order, None) == [NOW, late]


@pytest.mark.parametrize("entries, code", [([], "EMPTY_LIST"), ([OLD], "INCOMPLETE_LIST"), ([OLD, NEXT], "INCOMPLETE_LIST")])
def test_incomplete_list(entries, code):
    with pytest.raises(LawRejected) as caught:
        timeline(entries, None)
    assert caught.value.code == code


def test_law_that_is_only_scheduled_is_complete():
    assert timeline([NEXT], None) == [NEXT]


def test_repealed_law_starts_at_its_last_version():
    repeal = _entry("2026-12-20", 300, repeals=True)
    assert timeline([_entry("2020-01-01", 1), OLD, repeal], None) == [OLD, repeal]
    slots = settle([OLD, repeal], [], {OLD.key: "d"})
    assert [(s.entry, s.end) for s in slots] == [(OLD, date(2026, 12, 19))]


def test_list_between_a_repeal_and_the_next_law_is_complete():
    repeal, again = _entry("2026-12-20", 300, repeals=True), _entry("2027-06-01", 301, "scheduled")
    assert timeline([OLD, repeal, again], None) == timeline([OLD, repeal, again], OLD.effective) == [OLD, repeal, again]


def test_refetch_starts_at_the_earliest_change():
    TODAY = date(2028, 1, 1)  # 모든 판이 이미 시행됨
    assert refetch_from([NOW, NEXT], [_row(NOW), _row(NEXT)], TODAY) is None
    inserted = _entry("2027-03-01", 300, "scheduled")
    assert refetch_from([NOW, inserted, NEXT], [_row(NOW), _row(NEXT)], TODAY) == inserted.effective
    assert refetch_from([NOW, NEXT], [_row(NOW), _row(inserted), _row(NEXT)], TODAY) == inserted.effective  # 사라진 판
    assert refetch_from([NOW], [_row(NOW, on=False)], TODAY) == NOW.effective


def test_versions_of_today_and_later_are_always_fetched():
    rows, last = [_row(NOW), _row(NEXT)], _entry("2028-01-01", 1, "scheduled")
    assert refetch_from([NOW, NEXT], rows, date(2026, 12, 25)) == NEXT.effective
    assert refetch_from([NOW, NEXT], rows, NEXT.effective) == NEXT.effective
    assert refetch_from([NOW, NEXT], rows, NEXT.effective + timedelta(days=1)) is None
    assert refetch_from([NOW, NEXT, last], rows, date(2026, 12, 25)) == NEXT.effective  # 바뀐 날보다 이름
    assert refetch_from([NOW, _entry("2027-09-01", 2, repeals=True)], rows[:1], date(2026, 12, 25)) is None  # 폐지에는 본문이 없음


def test_changed_text_of_the_same_serial_gets_a_new_revision():
    row = _row(NEXT, "old")
    slot = settle([NEXT], [row], {NEXT.key: "new"})[0]
    assert (slot.stored, version_name(slot.entry, slot.revision)) == (None, "20270610-286771.2")
    assert settle([NEXT], [row], {NEXT.key: "old"})[0].stored is row
    assert settle([NEXT], [row], {})[0].stored is row


def test_row_whose_chunks_are_gone_is_not_used_again():
    row = _row(NEXT, on=False, searchable=False)
    slot = settle([NEXT], [row, _row(NEXT, "other", revision=2)], {NEXT.key: "d"})[0]
    assert (slot.stored, slot.revision) == (None, 3)


def test_each_version_ends_the_day_before_the_next():
    slots = settle([OLD, NOW, NEXT], [], {e.key: "d" for e in (OLD, NOW, NEXT)}, last_end=date(2030, 1, 1))
    assert [s.end for s in slots] == [NOW.effective - timedelta(days=1), NEXT.effective - timedelta(days=1), date(2030, 1, 1)]


def test_law_turned_off_as_a_whole_comes_back_as_it_was_used():
    def row(day, serial, end, revision=1, searchable=True, promulgated=None):
        return replace(_row(_entry(day, serial, promulgated=promulgated), on=False, revision=revision, searchable=searchable),
                       end=end and date.fromisoformat(end))
    used = [row("2026-10-08", 9, "2026-12-09"), row("2026-12-10", 10, "2027-06-09", revision=10), row("2027-08-01", 11, "2027-12-31")]  # 6월 9일 폐지, 8월 새 법, 연말에 끝
    replaced = [row("2026-12-10", 10, "2027-02-28", revision=2), row("2026-12-10", 99, None, promulgated="2020-01-01"),  # 글이 바뀐 판, 같은 날 먼저 공포된 판
                row("2027-03-01", 12, "2027-06-09"),  # 취소된 판
                row("2027-07-01", 13, None, searchable=False)]
    for rows in permutations([*used, *replaced]):
        assert last_used(rows) == used
    assert last_used([row("2026-10-08", 9, None)])[0].end is None and last_used([]) == []
