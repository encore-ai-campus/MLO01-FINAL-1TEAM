"""`retag` 가 무엇을 얼마나 볼지 고르는 규칙과 사전 지문."""
from datetime import datetime, timedelta

from rag_pipeline import index_dictionary
from rag_pipeline.jobs.sweep import Sweep, next_sweep
from rag_shared.current_version import KST

NOW = datetime(2026, 12, 25, 3, tzinfo=KST)
DONE = Sweep("a", "2026-12-24T03:00:00+09:00", finished=True)
ROW = {"concept_id": "C", "dict_version": "v1", "canonical_term": "결재", "synonyms": ["지결"], "knowledge_pack": "base",
       "allowed_depts": ["ALL_EMP"]}


def test_same_dictionary_looks_only_at_recently_changed_documents_with_a_day_of_overlap():
    sweep = next_sweep(DONE, "a", NOW)
    assert (sweep.started_at, sweep.finished) == (NOW.isoformat(), False)
    assert datetime.fromisoformat(sweep.since) == NOW - timedelta(days=2)


def test_everything_is_checked_when_the_dictionary_may_differ():
    assert next_sweep(None, "a", NOW).since is None
    # 사전이 b 로 바뀌어 다 훑다 말았는데 a 로 돌아옴: 일부 청크는 b 로 쓰였음
    half = next_sweep(DONE, "b", NOW)
    assert half.since is None and next_sweep(half, "a", NOW).since is None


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
