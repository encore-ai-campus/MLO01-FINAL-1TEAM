"""회사 설정 `search_tuning`: 범위, 비중 0 의 뜻, 동점 판정, 찾기 밖의 길까지 닿는지."""
import asyncio
import json
import random
from fractions import Fraction

import pytest
from fakes import TUNING, tuned
from pydantic import ValidationError
from readers import default_reader
from test_engine import CONCEPTS, D1, HR, TITLES, FakePorts, dictionary, edge, law, row  # noqa: F401 (사전 fixture)

from rag_api.knowledge_engine import laws
from rag_api.knowledge_engine.engine import fuse
from rag_api.knowledge_engine.types import GraphQuery, RetrievalQuery
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings import RETIRED_ENV, parse_setting

VALUE = TUNING.model_dump(mode="json")
RANGES = {
    "candidates.keyword": (5, 100), "candidates.vector": (5, 100), "candidates.results": (10, 100), "fusion.rrf_k": (1, 1000),
    "expansion.concepts": (1, 20), "expansion.tokens": (1, 20), "graph.seed_documents": (1, 10), "graph.hops": (1, 5),
    "display.snippet_chars": (50, 1000), "display.snippets_per_document": (1, 5), "display.references": (0, 20), "display.related_laws": (0, 10),
    "display.hidden_notices": (0, 10), "min_ms": (300, 1000)}
WEIGHTS = ("keyword", "vector", "graph", "expansion", "related_documents")


def changed(path, value):
    raw = json.loads(json.dumps(VALUE))
    *head, last = path.split(".")
    node = raw
    for part in head:
        node = node[part]
    node[last] = value
    return raw


def saved(path, value):
    try:
        parse_setting("search_tuning", changed(path, value))
        return True
    except ValidationError:
        return False


@pytest.mark.parametrize("path", RANGES)
def test_counts_take_both_ends_and_nothing_outside(path):
    low, high = RANGES[path]
    assert [saved(path, v) for v in (low - 1, low, high, high + 1, float(low), str(low), True, None)] == [False, True, True, False, False, False, False, False]


@pytest.mark.parametrize("name", WEIGHTS)
def test_only_the_channels_that_help_may_be_switched_off(name):
    path = f"fusion.{name}"
    assert [saved(path, v) for v in (0.01, 1, 10, 0.009, 10.01, -1, "1", True, None)] == [True] * 3 + [False] * 6
    assert saved(path, 0) is saved(path, 0.0) is (name not in ("keyword", "vector"))


def test_every_item_is_required_and_no_other_item_is_taken():
    assert saved("expansion.mode", "hierarchical") and not saved("expansion.mode", "FLAT") and not saved("typo", 1) and not saved("graph.typo", 1)
    for part, value in VALUE.items():
        for raw in ({k: v for k, v in VALUE.items() if k != part}, *({**VALUE, part: {k: v for k, v in value.items() if k != name}} for name in (value if isinstance(value, dict) else ()))):
            with pytest.raises(ValidationError):
                parse_setting("search_tuning", raw)


def test_every_old_name_points_at_a_real_item():
    """안내에 적은 자리가 실제로 있는 칸인지."""
    moved = [place.split("의 ")[1].split("(")[0] for place in RETIRED_ENV.values() if "'search_tuning'" in place]
    leaves = {f"{part}.{name}" for part, value in VALUE.items() if isinstance(value, dict) for name in value} | {"min_ms"}
    assert len(moved) == 20 and set(moved) == leaves - {"display.related_laws"}  # 코드에 박혀 있던 관련 법령 수에는 옛 이름이 없음


def found(tuning, strategy="hybrid"):
    """질문 · 넓힌 낱말 · 대표 사규 · 벡터 · 그래프에서 하나씩만 나오는 조각."""
    class Lanes(FakePorts):
        @property
        def keyword(self):
            ports, real = self, super().keyword

            class _KW(type(real)):
                async def search(self, flt, query, k):
                    ports.asked.append(query)
                    return [h for h in ports._kw if h.chunk_id == ("Q" if query == "지결 기한" else "E")]

                async def representative(self, flt, doc_ids, query):
                    ports.asked.append(tuple(doc_ids))
                    return [h for h in ports._rep if h.doc_id in doc_ids]
            return _KW()
    ports = Lanes([row("Q", doc_id="DQ", bm25=2.0), row("E", doc_id="DE", bm25=1.0)], [row("V", doc_id="DV", distance=0.1)],
                  [row("R", doc_id="XX-FIN-901", bm25=None), row("G", doc_id="DG", bm25=None)], graph_docs={"DQ": "제목"}, edges=[edge("precedes", "DQ", "DG", source_doc_id="DQ")])
    ports.asked = []
    res = asyncio.run(ports.engine().retrieve(RetrievalQuery("지결 기한", strategy, gate=Gate.READ, tuning=tuning), default_reader(HR), today=D1))
    return {c.chunk_id for c in res.chunks}, ports, res


def test_a_channel_of_weight_zero_is_neither_asked_nor_merged():
    on = {"expansion__mode": "hierarchical"}
    everything, _, _ = found(tuned(**on), "graph_hybrid")
    assert everything == {"Q", "E", "R", "V", "G"}
    chunks, ports, res = found(tuned(**on, fusion__expansion=0), "graph_hybrid")
    assert chunks == everything - {"E"} and "지출결의서 비용정산" not in ports.asked and all(t.source == "query" for t in res.trace.keyword_tokens)
    chunks, ports, _ = found(tuned(**on, fusion__related_documents=0), "graph_hybrid")
    assert chunks == everything - {"R"} and ("XX-FIN-901", "XX-FIN-902") not in ports.asked
    chunks, ports, res = found(tuned(**on, fusion__graph=0), "graph_hybrid")
    assert chunks == everything - {"G"} and not ports.step_calls and res.trace.graph_hits == 0


def test_off_searches_only_for_the_question():
    chunks, ports, res = found(tuned(expansion__mode="off"))
    assert chunks == {"Q", "V"} and ports.asked == ["지결 기한"] and [c.canonical_term for c in res.matched_concepts] == [CONCEPTS[0].canonical_term]


@pytest.mark.parametrize("k, first, second", [(1, 10, 0.01), (5, 10, 9.99), (60, 1.0, 1.0), (60, 0.1, 0.3), (1000, 0.01, 0.01), (1000, 10, 0.03)])
def test_scores_tie_exactly_when_they_are_equal(k, first, second):
    """범위 끝의 비중에서도 같은 점수가 갈리거나 다른 점수가 뭉치지 않음. 견주는 답은 분수로 따로 셈."""
    ranks, rnd = range(1, 31), random.Random(5)
    for _ in range(40):
        names, other = [f"C{i:02}" for i in ranks], rnd.sample(ranks, 30)
        rows = {rank: row(name, bm25=1.0, distance=0.1) for rank, name in zip(other, names, strict=True)}
        out = fuse([row(name, bm25=1.0) for name in names], [rows[i] for i in ranks], set(), tuned(fusion__rrf_k=k, fusion__keyword=first, fusion__vector=second, candidates__results=100))
        exact = {name: Fraction(str(first)) / (k + a) + Fraction(str(second)) / (k + b) for a, b, name in zip(ranks, other, names, strict=True)}
        assert [c.chunk_id for c in out] == sorted(names, key=lambda name: (-exact[name], name))


def test_weights_are_read_as_the_company_wrote_them():
    """0.1 + 0.2 는 0.3 과 같아 공식 사규가 앞, 1.0000000001 은 1 보다 커서 표준 양식이라도 앞."""
    one = lambda name, tier: [row(name, tier=tier, bm25=1.0, distance=0.1)]
    out = fuse(one("OFFICIAL", 1), one("FORM", 2), set(), tuned(fusion__keyword=0.3, fusion__vector=0.1, fusion__graph=0.2), one("FORM", 2))
    assert [c.chunk_id for c in out] == ["OFFICIAL", "FORM"]
    out = fuse(one("OFFICIAL", 1), one("FORM", 2), set(), tuned(fusion__rrf_k=1000, fusion__vector=1.0000000001))
    assert [c.chunk_id for c in out] == ["FORM", "OFFICIAL"]


def test_laws_of_the_same_score_keep_the_order_of_their_ids():
    one, two = law("Z", "LAW-Z"), law("Y", "LAW-Y")
    for k in (1, 60, 1000):
        assert [r.chunk_id for r in laws.rank_laws([one, two], [two, one], k, 0.21)] == ["Y", "Z"]


def test_the_numbers_on_the_screen_follow_the_setting():
    rows = [law(f"L{i}", f"LAW-{i}") for i in range(5)]
    assert [len(laws.fuse_laws(rows, rows, tuned(display__related_laws=n), 0.21)) for n in (0, 1, 4)] == [0, 1, 4]
    ports = FakePorts(discoverable=TITLES)
    hints = lambda n: asyncio.run(ports.engine().discoverable_hints("지출결의서 작성 규정", default_reader(HR), today=D1, tuning=tuned(display__hidden_notices=n)))
    assert [len(hints(n)) for n in (0, 1, 3)] == [0, 1, 3]


def test_the_workflow_goes_as_far_as_it_is_told():
    """원문 보기의 흐름도와 답변의 충돌 카드가 부르는 길. 회사 값은 엔진이 붙잡아 두지 않음."""
    chain = [edge("precedes", f"S{i}", f"S{i + 1}", source_doc_id="S0") for i in range(6)]
    names = [f"S{i}" for i in range(7)]
    ports = FakePorts(edges=chain, graph_docs={"S0": "제목"}, graph_targets=(dict.fromkeys(names, True), dict.fromkeys(names, "FIN"), dict.fromkeys(names, "제목")))
    far = lambda hops: [s["doc_id"] for s in asyncio.run(ports.engine().procedure_graph(GraphQuery(["S0"], gate=Gate.READ, hops=hops), default_reader(HR), today=D1))[0].meta["next_steps"]]
    assert far(1) == ["S1"] and far(3) == ["S1", "S2", "S3"] and len(far(5)) == 5
