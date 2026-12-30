"""`retag` 가 무엇을 얼마나 볼지 고르는 규칙과 사전 지문."""
import random
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from rag_pipeline import index_dictionary
from rag_pipeline.jobs.sweep import STAGES, Sweep, next_sweep
from rag_shared.current_version import KST

NOW = datetime(2026, 12, 25, 3, tzinfo=KST)
DONE = Sweep("a", "2026-12-24T03:00:00+09:00", finished=True)
ROW = {"concept_id": "C", "dict_version": "v1", "canonical_term": "결재", "synonyms": ["지결"], "knowledge_pack": "base",
       "allowed_depts": ["ALL_EMP"]}


def test_same_dictionary_looks_only_at_recently_changed_documents_with_a_day_of_overlap():
    sweep = next_sweep(DONE, "a", NOW.astimezone(UTC))  # DB 시각은 UTC 로 읽힘
    assert (sweep.started_at, sweep.finished) == (NOW.isoformat(), False)
    assert datetime.fromisoformat(sweep.since) == NOW - timedelta(days=2)


def test_everything_is_checked_when_the_dictionary_may_differ():
    assert next_sweep(None, "a", NOW).since is None
    # 사전이 b 로 바뀌어 다 훑다 말았는데 a 로 돌아옴: 일부 청크는 b 로 쓰였음
    half = next_sweep(DONE, "b", NOW)
    assert half.since is None and next_sweep(half, "a", NOW).since is None
    # 최근 문서만 보다가 바뀌어도 모두 봄. 기준 시각은 바뀐 것을 안 때
    recent, later = next_sweep(DONE, "a", NOW), NOW + timedelta(hours=1)
    recent.after = str(UUID(int=7))
    changed = next_sweep(recent, "b", later)
    assert (changed.since, changed.started_at, changed.after) == (None, later.isoformat(), recent.after)


@pytest.mark.parametrize("seed", range(200))
def test_every_item_is_last_seen_with_the_final_dictionary_and_never_from_the_start_again(seed):
    """아무 자리에서 몇 번이고 사전이 바뀌어도, 마쳤을 때 두 단계의 모든 항목을 마지막 사전으로 봤고 마지막으로 바뀐 뒤 한 번씩만 봄."""
    pick = random.Random(seed)
    items = {stage: [UUID(int=n + 1) for n in range(pick.randrange(6))] for stage in STAGES}
    total, page = sum(map(len, items.values())), pick.randint(1, 3)
    changes = [pick.randrange(total + 3) for _ in range(pick.randrange(5))]  # 이만큼 본 뒤 사전이 바뀜
    dictionary, seen, looked = 0, {}, 0
    sweep = next_sweep(None, "0", NOW)
    while True:
        after, _, until = sweep.window()
        rows = [i for i in items[sweep.stage] if i > after and (until is None or i <= until)][:page]
        for row in rows:
            if changes and looked >= changes[0]:
                changes.pop(0)
                dictionary, looked = dictionary + 1, 0
                place = (sweep.stage, sweep.after)
                sweep = next_sweep(sweep, str(dictionary), NOW)
                assert (sweep.stage, sweep.after) == place
                break
            seen[sweep.stage, row], sweep.after, looked = dictionary, str(row), looked + 1
        else:
            if len(rows) < page and not sweep.next_stage():
                break
    assert looked == total and set(seen.values()) <= {dictionary} and len(seen) == total


def test_an_unfinished_sweep_of_the_same_dictionary_continues():
    for half in (next_sweep(None, "a", NOW), next_sweep(DONE, "a", NOW)):
        assert next_sweep(half, "a", NOW + timedelta(days=1)) is half


def test_a_database_error_makes_the_next_run_start_the_same_sweep_over():
    sweep = Sweep("a", "2026-12-25T03:00:00+09:00", "2026-12-23T03:00:00+09:00", "laws", "x", redo=True)
    again = sweep.close()
    assert not again.finished and again == Sweep("a", sweep.started_at, sweep.since)
    assert Sweep("a", sweep.started_at).close().finished


def test_fingerprint_follows_terms_scope_and_tokenizer(monkeypatch):
    base = index_dictionary.dictionary_fingerprint([ROW])
    assert base == index_dictionary.dictionary_fingerprint([dict(ROW)])
    for change in ({"synonyms": ["지결", "지출"]}, {"canonical_term": "결재서"}, {"allowed_depts": ["FIN"]}, {"knowledge_pack": "it_service"}):
        assert index_dictionary.dictionary_fingerprint([ROW | change]) != base
    monkeypatch.setattr(index_dictionary, "tokenizer_version", lambda: "next")
    assert index_dictionary.dictionary_fingerprint([ROW]) != base
