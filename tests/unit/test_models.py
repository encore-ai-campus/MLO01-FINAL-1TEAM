"""모델을 붙이는 자리: 모델 파일의 검사와 계산, 쓸 수 없을 때 자리 표대로 하는지, 설정과 따로 읽는지."""
import asyncio
import dataclasses
import json
import logging
import time
from types import SimpleNamespace

import pytest
from fakes import settings_snapshot, tuned
from pydantic import ValidationError
from test_engine import D1, HR, FakePorts, cfg, dictionary, row, use_dictionary, CONCEPTS  # noqa: F401  (dictionary 는 autouse)
from trial_model import FEATURES, NAMES, chosen, model_text, open_slot, ref, trained

from readers import default_reader
from rag_api.knowledge_engine import ranking
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.knowledge_engine.types import Ranker
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.settings import models
from rag_shared import metrics
from rag_shared.models import inline, store
from rag_shared.models.inline import Unusable, parse, score
from rag_shared.models.slots import SLOTS, Features, Slot
from rag_shared.models.slots import Gate as SlotGate
from rag_shared.models.store import Held, ModelStopped, usable
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings import DEFAULTS, parse_setting

LEAF = [1.0]


def tree_model(*trees, **changes) -> str:
    return model_text(weights=[], trees=trees, **changes)


def test_a_model_adds_its_weights_and_the_leaf_of_every_tree():
    model = parse(model_text(base=0.5, weights=[2, 0, 0, 0], trees=[[[1, 0.3, 1, 2], [10], [20]], [[100]]]))
    assert score(model, [[1, 0.3, 0, 0], [0, 0.31, 0, 0]], time.monotonic()) == [112.5, 120.5]


@pytest.mark.parametrize("text", [
    "[]", "not json", model_text(typo=1), model_text(weights=[]), model_text(weights=[1.0]), model_text(weights=["1", 0, 0, 0]), model_text(weights=[True, 0, 0, 0]),
    model_text(weights=[1.0, 0, 0, 0]).replace("1.0", "NaN"), model_text(weights=[1.0, 0, 0, 0]).replace("1.0", "1e999"), model_text(base=None),
    model_text(features=["RRF", "b", "c", "d"]), model_text(features=["IT-FIN-008", "b", "c", "d"]), model_text(features=["rrf\n", "b", "c", "d"]), model_text(features=["a", "a", "c", "d"]),
    model_text(trained_with={"embedding": "kure"}), model_text(slot="Ranking"),
    tree_model([]), tree_model([[0, 1.0, 0, 1], LEAF]), tree_model([[0, 1.0, 1, 2], [0, 1.0, 1, 2], LEAF]), tree_model([[0, 1.0, 1, 5], LEAF]), tree_model([[4, 1.0, 1, 2], LEAF, LEAF]),
    tree_model([[0, 1.0, 1], LEAF]), tree_model([[-1, 1.0, 1, 2], LEAF, LEAF]),
    tree_model([LEAF] * (inline.MAX_NODES + 1)), tree_model(*[[LEAF]] * (inline.MAX_NODES + 1)), model_text(slot="a" * (inline.MAX_BYTES + 1))])
def test_a_model_that_could_loop_or_carry_text_is_refused(text):
    with pytest.raises(ValueError):
        parse(text)


@pytest.mark.parametrize("rows", [[[1, 1, 1, float("nan")]], [[1, 1, 1, None]], [["1", 1, 1, 1]], [[1e308, 1, 1, 1]]])
def test_one_value_that_is_not_a_number_stops_the_whole_question(rows):
    with pytest.raises(Unusable, match="not_finite"):
        score(parse(model_text(weights=[1e10, 0, 0, 0])), [[1, 1, 1, 1], *rows], time.monotonic())


def test_a_row_of_another_length_is_a_wrong_feature_function():
    with pytest.raises(Unusable, match="features"):
        score(parse(model_text()), [[1, 1, 1, 1], [1, 1, 1]], time.monotonic())


def test_the_largest_allowed_model_fits_in_the_limit_and_a_slow_one_is_cut():
    """한 줄로 늘어선 가장 깊은 나무: 후보 하나를 다 센 뒤에 시계를 보므로 넘는 시간은 후보 하나만큼."""
    deep = [[0, 0.0, n + 1, n + 1] for n in range(inline.MAX_NODES - 1)] + [LEAF]
    model = parse(tree_model(deep))
    started = time.monotonic()
    with pytest.raises(Unusable, match="slow"):
        score(model, [[1, 1, 1, 1]] * 1000, started)
    assert time.monotonic() - started < inline.LIMIT_S * 4


# --- 찾기의 차례 ---
ROWS = [row(f"D{n}::v1::c1", doc_id=f"D{n}", tier=1 + (n == 3), bm25=9.0 - n) for n in range(1, 6)]
VECTORS = [row(r["chunk_id"], doc_id=r["doc_id"], tier=r["source_tier"], distance=0.1 * n) for n, r in enumerate(ROWS, 1)]


class Vec:
    def embed_query(self, text):
        return [1.0]


def find(ranker=None, *, embedder=Vec()):
    ports = FakePorts(ROWS, VECTORS)
    engine = KnowledgeEngine(ports.keyword, ports.vector, ports.laws, ports.graph, ports.store, embedder, cfg(), waits=False)
    return asyncio.run(engine.retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=DEFAULTS["search_tuning"], ranker=ranker), default_reader(HR), today=D1))


def names(found):
    return [c.doc.doc_id for c in found.chunks]


def test_the_model_changes_only_the_order(monkeypatch):
    open_slot(monkeypatch)
    rule, by_model = find(), find(Ranker(7, parse(model_text())))
    assert names(rule) == ["D1", "D2", "D3", "D4", "D5"] and names(by_model) == names(rule)[::-1]
    assert (rule.ranked_by, by_model.ranked_by) == (None, 7)
    assert sorted(by_model.chunks, key=lambda c: c.chunk_id) == rule.chunks and by_model.vector_top1_cosine == rule.vector_top1_cosine


def test_equal_scores_keep_the_official_document_first_and_then_the_order_before(monkeypatch):
    open_slot(monkeypatch)
    assert names(find(Ranker(1, parse(model_text(weights=[0.0] * 4))))) == ["D1", "D2", "D4", "D5", "D3"]


@pytest.mark.parametrize("measure", [lambda found: [[float("nan")] * 4] * len(found), lambda found: found[0]["없는 이름"], lambda found: [], lambda found: time.sleep(0.06) or FEATURES.measure(found)])
def test_a_model_that_goes_wrong_leaves_the_rule_order(monkeypatch, measure):
    open_slot(monkeypatch, Features(NAMES, measure))
    found = find(Ranker(1, parse(model_text())))
    assert names(found) == ["D1", "D2", "D3", "D4", "D5"] and found.ranked_by is None


def test_a_dead_vector_channel_leaves_the_rule_order(monkeypatch):
    open_slot(monkeypatch)

    class Dead:
        def embed_query(self, text):
            raise TimeoutError
    found = find(Ranker(1, parse(model_text())), embedder=Dead())
    assert found.status.is_fallback and names(found) == names(find(embedder=Dead())) and found.ranked_by is None


def test_the_model_sees_the_numbers_of_the_answer_record(monkeypatch):
    seen = []
    open_slot(monkeypatch, Features(NAMES, lambda found: seen.extend(found) or FEATURES.measure(found)))
    from rag_api.qa.trail import candidate
    found = find(Ranker(1, parse(model_text())))
    recorded = [candidate(c) for c in found.chunks]
    key = lambda c: c["keyword_rank"]
    assert sorted(seen, key=key) == [{k: v for k, v in c.items() if k not in ("chunk_id", "grade")} for c in sorted(recorded, key=key)]


# --- 쓸 수 있는지 ---
def ready(text=None, *, embed_model="m", tuning=DEFAULTS["search_tuning"]):
    return ranking.ready(Held(ref(text or model_text()), parse(text or model_text())), embed_model, tuning)


def test_a_model_is_used_only_with_what_it_was_trained_with(monkeypatch):
    with pytest.raises(Unusable, match="features"):  # 제품: 붙인 특징이 없음
        ready()
    open_slot(monkeypatch)
    assert ready().version == 1 and ranking.ready(None, "m", DEFAULTS["search_tuning"]) is None
    assert ready(tuning=tuned(display__snippet_chars=50, min_ms=300))  # 찾은 것을 바꾸지 않는 칸
    for reason, change in {"embedding": {"embed_model": "other"}, "tuning": {"tuning": tuned(fusion__rrf_k=61)}, "features": {"text": model_text(features=NAMES[::-1])}}.items():
        with pytest.raises(Unusable, match=reason):
            ready(**change)
    with pytest.raises(Unusable, match="embedding"):  # 무엇으로 배웠는지 모름
        ready(model_text(trained_with={}))


def table_row(text, **changes):
    return {"kind": "inline", "content": text, "sha256": ref(text).sha256, "passed": True} | changes


@pytest.mark.parametrize("reason, row_of", [
    ("missing", lambda t: None), ("not_passed", lambda t: table_row(t, passed=False)), ("not_passed", lambda t: table_row(t, passed=None)), ("hash", lambda t: table_row(t + " ")),
    ("hash", lambda t: table_row(t, content=t + " ")), ("format", lambda t: table_row(t, kind="served")), ("format", lambda t: table_row(t, content="{}", sha256=ref("{}").sha256))])
def test_a_row_that_cannot_be_used_says_why(reason, row_of):
    text = model_text()
    wanted = ref("{}") if reason == "format" and row_of(text)["content"] == "{}" else ref(text)
    with pytest.raises(Unusable, match=reason):
        store.read_row("ranking", wanted, row_of(text))
    assert store.read_row("ranking", ref(text), table_row(text)) == parse(text)


def test_a_slot_that_must_stop_never_falls_back_to_the_rule(monkeypatch):
    """비밀을 지키는 자리(시험용): 이름과 판을 읽고, 없거나 틀리면 멈춤. 회사 설정에는 그것을 바꾸는 칸이 없음."""
    monkeypatch.setitem(SLOTS, "secret_test", Slot("pipeline", "stop", "served", None, SlotGate(zero=("left_amounts",))))
    text = json.dumps({"name": "pii-reader", "version": "3"})
    model = store.read_row("secret_test", ref(text), table_row(text, kind="served"))
    assert (model.name, model.version) == ("pii-reader", "3") and usable("secret_test", Held(ref(text), model)) == model
    for held in (None, Held(ref(text), reason="missing"), Held(ref(text), reason="unreadable")):
        with pytest.raises(ModelStopped):
            usable("secret_test", held)
        assert usable("ranking", held) is None
    for bad in ('{"name": "http://10.0.0.1/x", "version": "1"}', '{"name": "a"}', '{"name": "a", "version": "1", "url": "x"}'):
        with pytest.raises(Unusable, match="format"):
            store.read_row("secret_test", ref(bad), table_row(bad, kind="served"))
    with pytest.raises(ValidationError):
        parse_setting("model_ranking", chosen() | {"on_failure": "rule"})


# --- 앱에 올리기 ---
class Table:
    def __init__(self, **texts):
        self.texts, self.reads, self.broken = texts, 0, None

    async def fetchrow(self, sql, slot, version):
        self.reads += 1
        if self.broken:
            raise self.broken
        text = self.texts.get(f"v{version}")
        return text and table_row(text)


def state_of(champion=None, shadow=None):
    snapshot = settings_snapshot(model_ranking=parse_setting("model_ranking", chosen(champion, shadow)))
    return SimpleNamespace(settings_snapshot=snapshot, engine=SimpleNamespace(cfg=SimpleNamespace(embed_model="m")))


def follow(state, table):
    asyncio.run(models.follow(state, table))
    return models.ranker(state, state.settings_snapshot, "champion"), models.ranker(state, state.settings_snapshot, "shadow")


def test_models_are_read_once_and_again_only_when_they_could_not_be_read(monkeypatch, caplog):
    open_slot(monkeypatch)
    text, table = model_text(), Table(v1=model_text())
    assert follow(state_of(), table) == (None, None) and table.reads == 0  # 고른 것이 없으면 표를 보지 않음
    state = state_of(ref(text), ref(text, 2))
    assert models.ranker(state, state.settings_snapshot, "champion") is None  # 아직 읽지 않음
    table.broken = PermissionError("denied")
    with caplog.at_level(logging.WARNING):
        assert follow(state, table) == follow(state, table) == (None, None)
    assert [r.code for r in caplog.records if r.event == "model.unusable"] == ["unreadable"] * 2  # 자리와 판마다 한 번
    table.broken = None
    champion, shadow = follow(state, table)
    assert champion.version == 1 and shadow is None  # 둘째 판은 표에 없음
    reads = table.reads
    follow(state, table)
    assert table.reads == reads + 1  # 읽은 판은 다시 읽지 않음
    state.settings_snapshot = state_of().settings_snapshot
    assert follow(state, table) == (None, None) and state.models == {}


def test_a_changed_dictionary_is_only_told(monkeypatch, caplog):
    open_slot(monkeypatch)
    words = [(c.canonical_term, c.synonyms) for c in CONCEPTS]
    text = model_text(trained_with=trained("m", dictionary=words))
    state, table = state_of(ref(text)), Table(v1=text)
    with caplog.at_level(logging.WARNING):
        assert follow(state, table)[0] and not caplog.records
        use_dictionary([dataclasses.replace(c, description="고친 설명") for c in CONCEPTS], "f2")
        assert follow(state, table)[0] and not caplog.records
        use_dictionary([dataclasses.replace(CONCEPTS[0], synonyms=("지결",)), *CONCEPTS[1:]], "f3")
        assert follow(state, table)[0] and follow(state, table)[0]
    assert [r.event for r in caplog.records] == ["model.dictionary_changed"]


def test_the_product_has_no_model():
    assert SLOTS.keys() == {"ranking"} and SLOTS["ranking"].features is None and DEFAULTS["model_ranking"].model_dump() == {"champion": None, "shadow": None}


def in_use():
    return next(s.value for s in metrics.MODEL_INFO.collect()[0].samples if s.labels["slot"] == "ranking")


def test_the_number_and_the_log_say_the_rule_while_the_rule_answers(monkeypatch, caplog):
    """쓰는 것처럼 보이는데 모든 질문이 규칙인 때: 특징이 코드에 없음, 찾는 값이 배운 때와 다름."""
    text = model_text()
    state, table = state_of(champion=ref(text)), Table(v1=text)
    told = lambda: [(r.event, r.code) for r in caplog.records if getattr(r, "event", None) == "model.unusable"]
    assert follow(state, table)[0] is None and in_use() == 0 and told() == [("model.unusable", "features")]
    open_slot(monkeypatch)
    follow(state, table)
    assert in_use() == 1 and models.not_used(state, "search_tuning") == []
    before = state.settings_snapshot
    state.settings_snapshot = settings_snapshot(model_ranking=before.model_ranking, search_tuning=tuned(fusion__rrf_k=30))
    for _ in range(3):  # 갱신마다 되풀이하지 않음
        follow(state, table)
    assert in_use() == 0 and told()[1:] == [("model.unusable", "tuning")] and models.not_used(state, "search_tuning") == ["WARN:MODEL_NOT_USED:model_ranking:champion:tuning"]
    state.settings_snapshot = before
    follow(state, table)
    assert in_use() == 1 and models.not_used(state, "search_tuning") == []


@pytest.mark.parametrize("on_failure", ["rule", "stop"])
def test_every_slot_of_the_server_is_told_by_its_own_model(monkeypatch, caplog, on_failure):
    """시험용 자리 하나를 더함: 그 자리에서 읽은 것으로 말하고, `stop` 자리도 갱신을 끊지 않음."""
    monkeypatch.setitem(SLOTS, "trial_test", Slot("server", on_failure, "served", None, SlotGate(zero=("left_amounts",))))
    text = json.dumps({"name": "reader", "version": "3"})

    class Served:
        async def fetchrow(self, sql, slot, version):
            return table_row(text, kind="served") if (slot, version) == ("trial_test", 4) else None
    shown = lambda: {s.labels["slot"]: s.value for s in metrics.MODEL_INFO.collect()[0].samples}
    state = state_of()
    state.settings_snapshot.model_trial_test = parse_setting("model_ranking", chosen(ref(text, 4), ref(text, 5)))
    asyncio.run(models.follow(state, Served()))
    assert (shown()["trial_test"], shown()["ranking"]) == (4, 0)
    assert [(r.key, r.version, r.code) for r in caplog.records if getattr(r, "event", None) == "model.unusable"] == [("model_trial_test", 5, "missing")]
    assert models.not_used(state, "search_tuning") == ["WARN:MODEL_NOT_USED:model_trial_test:shadow:missing"]
