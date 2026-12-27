"""부딪치는 조항 찾기의 셈: 자르기와 답한 것 빼기, 시간 제한. DB 는 `tests/integration/test_api_conflict_candidates.py`."""
import time

import pytest

from rag_pipeline.conflict_check import DOCS_PER_UPLOAD, LINES_PER_DOC, Scale, best, matches, unanswered
from rag_shared.clause_numbers import Weights

SOON = time.monotonic() + 600


def found(chunks, near, *, line_min=0.3, deadline=SOON):
    rows = [{"n": n, "chunk_id": chunk, "doc_id": doc, "content": text} for n, chunk, doc, text in near]
    return matches([(f"MINE::v1::c{n:03}", text) for n, text in enumerate(chunks)], rows, Scale(Weights(), line_min, deadline))


def chosen_of(got, answered, first=frozenset()):
    return best(unanswered(got, answered), first)


def pairs(chosen):
    return {doc: [(m.mine.line.text, m.theirs.line.text) for m in some] for doc, some in chosen.items()}


def test_only_lines_about_the_same_thing_with_no_shared_value_are_matched():
    got = found(["점심 식대는 1만 원이다."], [(0, "a", "A", "점심 식대는 12,000원이다. 점심 식대는 1만 원이다."), (0, "b", "B", "연체 이자는 5만 원이다."), (0, "c", "C", "점심 식대는 10일이다.")], line_min=0.6)
    assert pairs(chosen_of(got, set())) == {"A": [("점심 식대는 1만 원이다.", "점심 식대는 12,000원이다.")]}
    assert not found(["점심 식대는 1만 원이다."], [(0, "a", "A", "점심 식대는 12,000원이다.")], line_min=1.0)


def test_an_answered_pair_gives_its_place_to_the_next_one():
    """가장 닮은 셋에 답하면 넷째가 올라옴: 자르고 나서 빼면 영영 안 나옴."""
    theirs = [f"점심 식대는 {n}만 원이다{'.' if n == 2 else ' ' + '가나다라마바사아'[:n] + '다.'}" for n in range(2, 6)]
    got = found(["점심 식대는 1만 원이다."], [(0, "a", "A", "\n".join(theirs))])
    first = chosen_of(got, set())["A"]
    assert len(got) == 4 and len(first) == LINES_PER_DOC == 3
    rest = chosen_of(got, {m.digests for m in first})["A"]
    assert len(rest) == 1 and rest[0] not in first
    assert chosen_of(got, {m.digests for m in got}) == {}


def test_the_most_alike_documents_are_kept_and_a_line_repeated_in_two_chunks_is_one():
    near = [(0, f"c{n}", f"D{n:02}", f"점심 식대는 {n + 2}만 원이다{' 그리고' * n}.") for n in range(DOCS_PER_UPLOAD + 2)]
    chosen = chosen_of(found(["점심 식대는 1만 원이다."], near), set())
    assert sorted(chosen) == [f"D{n:02}" for n in range(DOCS_PER_UPLOAD)]
    last = f"D{DOCS_PER_UPLOAD + 1}"
    assert set(chosen_of(found(["점심 식대는 1만 원이다."], near), set(), {last})) == {last, *(f"D{n:02}" for n in range(DOCS_PER_UPLOAD - 1))}  # 먼저 담을 문서는 덜 닮아도 듦
    twice = found(["점심 식대는 1만 원이다.", "점심 식대는 1만 원이다."], [(n, chunk, "A", "점심 식대는 3만 원이다.") for n in (0, 1) for chunk in ("a", "b")])
    assert len(twice) == 4 and len(chosen_of(twice, set())["A"]) == 1


def test_it_stops_at_the_deadline():
    with pytest.raises(TimeoutError):
        found(["점심 식대는 1만 원이다."], [(0, "a", "A", "점심 식대는 3만 원이다.")], deadline=time.monotonic() - 1)
