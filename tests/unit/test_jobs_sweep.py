"""`retag` 가 무엇을 얼마나 볼지 고르는 규칙과 사전 지문."""
from datetime import datetime, timedelta

from rag_pipeline import index_dictionary
from rag_pipeline.jobs.retag import next_sweep
from rag_shared.current_version import KST

NOW = datetime(2026, 12, 25, 3, tzinfo=KST)
DONE = {"fingerprint": "a", "started_at": "2026-12-24T03:00:00+09:00"}
ROW = {"concept_id": "C", "dict_version": "v1", "canonical_term": "결재", "synonyms": ["지결"], "knowledge_pack": "base",
       "allowed_depts": ["ALL_EMP"]}


def test_same_dictionary_looks_only_at_recently_changed_documents_with_a_day_of_overlap():
    sweep = next_sweep({"done": DONE}, "a", NOW)
    assert (sweep["full"], sweep["started_at"]) == (False, NOW.isoformat())
    assert datetime.fromisoformat(sweep["since"]) == NOW - timedelta(days=2)


def test_everything_is_checked_when_the_dictionary_may_differ():
    assert next_sweep({}, "a", NOW)["full"] and next_sweep({"done": DONE}, "b", NOW)["full"]
    # 사전이 b 로 바뀌어 다 훑다 말았는데 a 로 돌아옴: 일부 청크는 b 로 쓰였음
    half = next_sweep({"done": DONE}, "b", NOW)
    back = next_sweep({"done": DONE, "sweep": half}, "a", NOW)
    assert back["full"] and back["since"] is None
    # 최근 것만 보다 만 것은 모두 a 로 썼으므로 다시 최근 것만
    assert not next_sweep({"done": DONE, "sweep": next_sweep({"done": DONE}, "a", NOW)}, "a", NOW)["full"]


def test_an_unfinished_sweep_of_the_same_dictionary_continues():
    half = next_sweep({}, "a", NOW) | {"after": "x"}
    assert next_sweep({"sweep": half}, "a", NOW + timedelta(days=1)) is half


def test_fingerprint_follows_terms_scope_and_tokenizer(monkeypatch):
    base = index_dictionary.dictionary_fingerprint([ROW])
    assert base == index_dictionary.dictionary_fingerprint([dict(ROW)])
    for change in ({"synonyms": ["지결", "지출"]}, {"canonical_term": "결재서"}, {"allowed_depts": ["FIN"]}, {"knowledge_pack": "it_service"}):
        assert index_dictionary.dictionary_fingerprint([ROW | change]) != base
    monkeypatch.setattr(index_dictionary, "tokenizer_version", lambda: "next")
    assert index_dictionary.dictionary_fingerprint([ROW]) != base
