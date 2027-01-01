"""Track ① P1-A 단위 시험: vector_rank · evidence_set R3(Single/Multi-hop) · hierarchical 계층 확장."""
from __future__ import annotations

import ast
import asyncio
import math
from datetime import date, datetime
from pathlib import Path
from uuid import UUID

import pytest

from fakes import TUNING, tuned
from readers import default_reader
from rag_api.auth.context import AuthContext
from rag_api.contracts.qa import QARequest
from rag_api.knowledge_engine import engine, term_stats
from rag_api.knowledge_engine.engine import KnowledgeEngine, fuse
from rag_api.knowledge_engine.ports import IndexUnavailable, KeywordHit, VectorHit
from rag_api.knowledge_engine.term_stats import TermStats, evidence_union_coverage, top_coverage_chunks
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.qa import service as qa_service
from rag_api.qa.evidence import Judged, Question, judge
from rag_api.qa.trail import AnswerTrail
from rag_api.settings import ontology
from rag_api.settings.ontology import Concept, OntologyDictionary
from rag_api.shared.config import Config
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.answer_evidence import Coverage, ProcedureCoverage
from rag_shared.tokenize import ConceptTerm, load_dictionary
from test_engine import CONCEPTS, D1, HR, Embedder, FakePorts, cfg, row
from test_qa import FIN, RULES, SETTINGS, STEPS, FakeEngine, chunk, result

K = TUNING.candidates.keyword


@pytest.fixture(autouse=True)
def reset_dictionary():
    engine._term_tokens.cache_clear()
    load_dictionary([ConceptTerm(c.canonical_term, c.synonyms) for c in CONCEPTS], "v1.0")
    ontology._current = OntologyDictionary("v1.0:3", CONCEPTS)


def test_vector_rank_recorded_in_fuse_and_none_without_vector():
    kw_rows = [row("A", bm25=3.0), row("B", bm25=2.0)]
    vec_rows = [row("B", distance=0.1), row("C", distance=0.3)]
    out = fuse(kw_rows, vec_rows, {"지결"}, TUNING)
    by_id = {c.chunk_id: c for c in out}
    assert by_id["B"].vector_rank == 1 and by_id["C"].vector_rank == 2
    assert by_id["A"].vector_rank is None
    assert (by_id["A"].keyword_rank, by_id["B"].keyword_rank, by_id["C"].keyword_rank) == (1, 2, None)


def test_term_stats_has_no_qa_import_and_computes_union_and_single_coverage():
    """P1-5: term_stats.py 는 qa 패키지를 import 하지 않으며 순환 참조 0건."""
    src = Path(term_stats.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = [
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    ] + [
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    ]
    assert not any("qa" in mod.split(".") for mod in imported)

    stats = TermStats(100, {})
    c1 = chunk("D1", lexemes=("a", "b"))
    c2 = chunk("D2", lexemes=("c", "d"))
    tokens = ["a", "b", "c", "d", "e"]
    assert top_coverage_chunks([c1, c2], tokens, stats) == pytest.approx(0.4)
    assert evidence_union_coverage([c1, c2], tokens, stats) == pytest.approx(0.8)
    assert top_coverage_chunks([], tokens, stats) is None
    assert evidence_union_coverage([c1], [], stats) is None


def test_a_procedure_question_may_join_its_evidence():
    """절차 질문은 조각 하나로 모자라도 합쳐서 담으면 됨(`coverage.procedure`). 보는 조각 수 · 다른 질문 · 임베딩 장애는 그대로."""
    stats = TermStats(100, {})
    tokens = ["t1", "t2", "t3", "t4", "t5", "t6", "t7", "t8", "t9", "t10"]
    default = DEFAULTS["answer_evidence"]
    together = default.model_copy(update={"coverage": Coverage(chunks=5, min=0.40, procedure=ProcedureCoverage(one=0.25, joined=0.50))})

    # 1) 6위 청크만 덮음 1.0 이고 상위 5청크는 덮음 0.0 -> 기본값은 통과하지만 다섯만 보면 차단
    noise_at_6 = result([chunk(f"N{i}", lexemes=()) for i in range(5)] + [chunk("N6", lexemes=tokens)], cosine=0.5)
    assert judge(noise_at_6, Question(tokens), stats, default).lacking is False
    assert judge(noise_at_6, Question(tokens, False), stats, together).lacking is True
    assert judge(noise_at_6, Question(tokens, True), stats, together).lacking is True

    # 2) 분산 근거: 각 청크 3/10 (0.30 < 0.40, >= 0.25), 합집합 6/10 (0.60 >= 0.50)
    distributed = result(
        [chunk("A", lexemes=("t1", "t2", "t3")), chunk("B", lexemes=("t4", "t5", "t6"))],
        cosine=0.5,
    )
    # 절차 질문만 합쳐서 봄
    assert judge(distributed, Question(tokens, False), stats, together).lacking is True
    assert judge(distributed, Question(tokens, True), stats, together).lacking is False

    # 3) 절차 질문이어도 single_max < 0.25 또는 union_cov < 0.50 이면 차단
    too_thin = result(
        [chunk("A", lexemes=("t1", "t2")), chunk("B", lexemes=("t3", "t4")), chunk("C", lexemes=("t5", "t6"))],
        cosine=0.5,
    )  # single_max=0.20 < 0.25, union=0.60
    assert judge(too_thin, Question(tokens, True), stats, together).lacking is True

    low_union = result(
        [chunk("A", lexemes=("t1", "t2", "t3")), chunk("B", lexemes=("t3", "t4"))],
        cosine=0.5,
    )  # single_max=0.30, union=0.40 < 0.50
    assert judge(low_union, Question(tokens, True), stats, together).lacking is True

    # 4) P0-4 장애 분리: 코사인 미달은 합집합이 1.0 이어도 차단, 임베딩 장애(cosine=None)면 덮음만 판정, 토큰 비면 코사인만
    assert judge(distributed, Question(tokens, True), stats, together).lacking is False
    low_cos = result([chunk("A", lexemes=tokens)], cosine=0.20)
    assert judge(low_cos, Question(tokens, True), stats, together).lacking is True
    emb_down = result([chunk("A", lexemes=("t1", "t2", "t3")), chunk("B", lexemes=("t4", "t5", "t6"))], is_fallback=True)
    assert judge(emb_down, Question(tokens, False), stats, together).lacking is True
    assert judge(emb_down, Question(tokens, True), stats, together).lacking is False
    assert judge(result([chunk("A", lexemes=())], cosine=0.5), Question([], False), stats, together).lacking is False
    assert judge(result([chunk("A", lexemes=())], cosine=0.1), Question([], False), stats, together).lacking is True


def test_qa_service_says_whether_it_is_a_procedure_question(monkeypatch):
    """찾는 방법과 같은 판별을 판정에도 넘김."""
    seen: list[bool] = []
    monkeypatch.setattr(term_stats, "_current", TermStats(100, {}))
    monkeypatch.setattr(
        qa_service, "judge", lambda res, asked, stats, rule: seen.append(asked.procedure) or Judged(True, 10),
    )
    eng = FakeEngine(result([chunk("A")]))
    asyncio.run(qa_service.answer(eng, None, RULES, SETTINGS, QARequest(question="정산 기한"), default_reader(FIN), "t1", D1, trail=AnswerTrail()))
    asyncio.run(qa_service.answer(eng, None, RULES, SETTINGS, QARequest(question=STEPS[0]), default_reader(FIN), "t2", D1, trail=AnswerTrail()))
    assert seen == [False, True]


class _MultiLanePorts(FakePorts):
    """Lane 1(원본) · Lane 2(확장 전용) · Lane 3(대표 사규) 호출 인자와 결과를 분리 기록하는 가짜 포트."""

    def __init__(self, search_by_query: dict[str, list[dict]], vector_rows=(), rep_rows=(), *, fail=(), **kw):
        all_kw = [r for rows in search_by_query.values() for r in rows]
        self.fail = set(fail)  # 이 질의(또는 "rep")의 호출은 IndexUnavailable
        super().__init__(all_kw, vector_rows, rep_rows, **kw)
        self._search_by_query = {
            q: [KeywordHit(r["chunk_id"], r["doc_id"], r.get("bm25")) for r in rows]
            for q, rows in search_by_query.items()
        }
        self.keyword_queries: list[tuple[str, int]] = []
        self.rep_calls: list[tuple[list[str], str]] = []

    @property
    def keyword(self):
        ports = self

        class _KW:
            async def search(self, flt, query, k):
                ports.keyword_queries.append((query, k))
                ports.calls["keyword"] = (flt, (query, k))
                if query in ports.fail:
                    raise IndexUnavailable("keyword down")
                return list(ports._search_by_query.get(query, []))

            async def representative(self, flt, doc_ids, query):
                ports.rep_calls.append((list(doc_ids), query))
                ports.calls["representative"] = (flt, (list(doc_ids), query))
                if "rep" in ports.fail:
                    raise IndexUnavailable("representative down")
                return list(ports._rep)

            async def term_stats(self, today):
                return TermStats(0, {})

        return _KW()


def test_hierarchical_expansion_separates_lanes_avoids_double_counting_and_preserves_orig_bm25():
    """P2-1: Lane 1(원본 1.0) · Lane 2(확장 전용 0.4, 원본 토큰 미포함) · Lane 3(대표 사규 0.25) 분리 융합 및 원본 bm25 우선."""
    orig_row = row("ORIG-1", doc_id="D-ORIG", bm25=4.0, lexemes=("지결", "기한"))
    both_row_l1 = row("BOTH-1", doc_id="D-BOTH", bm25=2.0, lexemes=("지결", "지출결의서"))
    both_row_l2 = row("BOTH-1", doc_id="D-BOTH", bm25=9.5, lexemes=("지결", "지출결의서"))
    exp_only_row = row("EXP-1", doc_id="D-EXP", bm25=5.0, lexemes=("지출결의서", "비용정산"))
    rel_row = row("REL-1", doc_id="XX-FIN-902", bm25=None, lexemes=("안내",))
    vec_row = row("VEC-1", doc_id="D-VEC", distance=0.2, lexemes=("정산",))

    ports = _MultiLanePorts(
        search_by_query={
            "지결 기한": [orig_row, both_row_l1],
            "지출결의서 비용정산": [exp_only_row, both_row_l2],
        },
        vector_rows=[vec_row],
        rep_rows=[rel_row],
    )
    tuning = tuned(expansion__mode="hierarchical", fusion__expansion=0.4, fusion__related_documents=0.25)
    res = asyncio.run(ports.engine().retrieve(RetrievalQuery("지결 기한", gate=Gate.READ, tuning=tuning), default_reader(HR), today=D1))

    # Lane 1 = 원본 토큰만, Lane 2 = 확장 전용 토큰만(원본 "지결", "기한" 미포함!)
    assert ports.keyword_queries == [("지결 기한", K), ("지출결의서 비용정산", K)]
    # Lane 3 = 대표 사규 + 원본 질의
    assert ports.rep_calls == [(["XX-FIN-901", "XX-FIN-902"], "지결 기한")]

    by_id = {c.chunk_id: c for c in res.chunks}
    # RRF 가중치: ORIG-1(1.0/61) > EXP-1(0.4/61) > REL-1(0.25/61)
    assert math.isclose(by_id["ORIG-1"].rrf, 1.0 / 61)
    assert math.isclose(by_id["EXP-1"].rrf, 0.4 / 61)
    assert math.isclose(by_id["REL-1"].rrf, 0.25 / 61)
    assert math.isclose(by_id["VEC-1"].rrf, 1.0 / 61)
    assert by_id["VEC-1"].vector_rank == 1
    # BOTH-1: Lane 1 rank 2 (1.0/62) + Lane 2 rank 2 (0.4/62), bm25/keyword_rank 는 원본 Lane 1 우선(2.0, rank 2)!
    assert math.isclose(by_id["BOTH-1"].rrf, 1.0 / 62 + 0.4 / 62)
    assert (by_id["BOTH-1"].bm25, by_id["BOTH-1"].keyword_rank) == (2.0, 2)
    # EXP-1: Lane 1 미등장이므로 Lane 2 값 보충
    assert (by_id["EXP-1"].bm25, by_id["EXP-1"].keyword_rank) == (5.0, 1)
    # 순위: BOTH-1(0.02258) > ORIG-1/VEC-1(0.01639) > EXP-1(0.00656) > REL-1(0.00410)
    assert res.chunks[0].chunk_id == "BOTH-1"
    assert res.chunks.index(by_id["ORIG-1"]) < res.chunks.index(by_id["EXP-1"]) < res.chunks.index(by_id["REL-1"])


@pytest.mark.parametrize("fail, kept", [
    ({"지결 기한"}, {"VEC-1"}),  # 원본 실패 → 키워드 채널 실패, 평면 모드처럼 벡터만(503 아님)
    ({"rep"}, {"ORIG-1", "EXP-1", "VEC-1"}),  # 대표 사규만 실패 → 그 목록만 비움
    ({"지출결의서 비용정산"}, {"ORIG-1", "REL-1", "VEC-1"}),  # 확장 질의만 실패 → 그 목록만 비움
])
def test_hierarchical_keyword_lane_failure_follows_flat_rules(caplog, fail, kept):
    """계층 확장의 키워드 세 갈래도 평면 `_keyword` 와 같은 규칙: 장애는 search.keyword_fallback 로그 한 번, 하나만 못 읽어도 폴백으로 표시."""
    ports = _MultiLanePorts(
        {"지결 기한": [row("ORIG-1", doc_id="D-ORIG", bm25=3.0)],
         "지출결의서 비용정산": [row("EXP-1", doc_id="D-EXP", bm25=2.0)]},
        [row("VEC-1", doc_id="D-VEC", distance=0.2)],
        [row("REL-1", doc_id="XX-FIN-902", bm25=None)],
        fail=fail,
    )
    tuning = tuned(expansion__mode="hierarchical")
    with caplog.at_level("WARNING", logger="rag_api.knowledge_engine.engine"):
        res = asyncio.run(ports.engine().retrieve(RetrievalQuery("지결 기한", gate=Gate.READ, tuning=tuning), default_reader(HR), today=D1))
    assert {c.chunk_id for c in res.chunks} == kept
    assert res.status.is_fallback and res.status.reason_codes == ()
    assert [getattr(r, "event", None) for r in caplog.records] == ["search.keyword_fallback"]


@pytest.mark.parametrize("fail, kept", [(set(), {"ORIG-1", "REL-1", "VEC-1"}), ({"rep"}, {"ORIG-1", "VEC-1"})])
def test_flat_search_without_the_related_documents_is_marked(fail, kept):
    ports = _MultiLanePorts({"지결 기한 지출결의서 비용정산": [row("ORIG-1", doc_id="D-ORIG", bm25=3.0)]}, [row("VEC-1", doc_id="D-VEC", distance=0.2)],
                            [row("REL-1", doc_id="XX-FIN-902", bm25=None)], fail=fail)
    query = RetrievalQuery("지결 기한", gate=Gate.READ, tuning=tuned(expansion__mode="flat"))
    res = asyncio.run(ports.engine().retrieve(query, default_reader(HR), today=D1))
    assert {c.chunk_id for c in res.chunks} == kept and res.status == engine.Status(bool(fail), ())


def test_hierarchical_disabled_expansion_or_zero_related_weight_skips_extra_lanes():
    """확장 꺼짐 시 Lane 2·3 미실행, `fusion.related_documents` 0 이면 Lane 3 미실행."""
    orig_row = row("ORIG-1", doc_id="D-ORIG", bm25=3.0)
    ports = _MultiLanePorts({"지결 기한": [orig_row]}, [], [row("REL-1", doc_id="XX-FIN-901", bm25=None)])
    res_off = asyncio.run(
        ports.engine().retrieve(
            RetrievalQuery("지결 기한", gate=Gate.READ, tuning=tuned(expansion__mode="off")), default_reader(HR), today=D1
        )
    )
    assert ports.keyword_queries == [("지결 기한", K)] and ports.rep_calls == []
    assert [c.chunk_id for c in res_off.chunks] == ["ORIG-1"]

    ports2 = _MultiLanePorts(
        {"지결 기한": [orig_row], "지출결의서 비용정산": [row("EXP-1", doc_id="D-EXP", bm25=2.0)]},
        [],
        [row("REL-1", doc_id="XX-FIN-901", bm25=None)],
    )
    res_no_rel = asyncio.run(
        ports2.engine().retrieve(RetrievalQuery("지결 기한", gate=Gate.READ, tuning=tuned(expansion__mode="hierarchical", fusion__related_documents=0.0)), default_reader(HR), today=D1)
    )
    assert ports2.keyword_queries == [("지결 기한", K), ("지출결의서 비용정산", K)]
    assert ports2.rep_calls == []
    assert [c.chunk_id for c in res_no_rel.chunks] == ["ORIG-1", "EXP-1"]


def test_hierarchical_graph_hybrid_seeds_and_hydrate_drop_filter():
    """1차 RRF 씨앗에 Lane 2/3 포함, _graph 대표 청크는 orig_query 우선, hydrate 제외 후보는 모든 레인에서 탈락."""
    from rag_api.knowledge_engine.ports import GraphEdge

    drop_l1 = row("DROP-L1", doc_id="D-DROP", bm25=9.0)
    ok_l2 = row("OK-L2", doc_id="D-SEED", bm25=5.0)
    neighbor = row("NB-1", doc_id="D-NEXT", bm25=1.0)
    ports = _MultiLanePorts(
        search_by_query={"지결 기한": [drop_l1], "지출결의서 비용정산": [ok_l2]},
        vector_rows=[],
        rep_rows=[ok_l2, neighbor],
        edges=[GraphEdge("precedes", "D-SEED", "D-NEXT", None, "D-SEED", None, UUID(int=1))],
        graph_docs={"D-SEED": "씨앗 문서"},
        edge_sources={"D-SEED": None},
        drop_chunk_ids=("DROP-L1",),
    )
    tuning = tuned(expansion__mode="hierarchical", fusion__related_documents=0.0, graph__seed_documents=2)
    res = asyncio.run(ports.engine().retrieve(RetrievalQuery("지결 기한", strategy="graph_hybrid", gate=Gate.READ, tuning=tuning), default_reader(HR), today=D1))
    assert "DROP-L1" not in [c.chunk_id for c in res.chunks]
    # 1차 RRF 씨앗에 Lane 2(D-SEED)가 포함되고 _graph() 대표 청크 조회는 orig_query("지결 기한") 사용
    assert ports.rep_calls == [(["D-SEED", "D-NEXT"], "지결 기한")]
    by_id = {c.chunk_id: c for c in res.chunks}
    assert by_id["OK-L2"].graph_rank == 1 and by_id["NB-1"].graph_rank == 2

