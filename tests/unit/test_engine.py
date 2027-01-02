import asyncio
import json
import math
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
import uuid
from uuid import UUID

import asyncpg
import pytest

from fakes import TUNING, tuned
from readers import default_reader
from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine import engine, pg_backend
from rag_api.knowledge_engine.acl import access_filter, predicate
from rag_api.knowledge_engine.conflict_priority import Pair, Side
from rag_api.knowledge_engine.engine import KnowledgeEngine, build_graph_meta, expand, filter_graph, fuse
from rag_api.knowledge_engine.pg_backend import PgKeywordIndex, PgLawIndex, PgVectorIndex
from rag_api.knowledge_engine.ports import ArchiveQuery, GraphEdge, IndexUnavailable, KeywordHit, LawRow, VectorHit
from rag_api.knowledge_engine.term_stats import TermStats
from rag_api.knowledge_engine.types import DiscoverHint, GraphDoc, GraphItem, GraphQuery, KeywordToken, RetrievalQuery
from rag_api.settings import ontology
from rag_api.settings.ontology import Concept, OntologyDictionary
from rag_api.shared.config import Config
from rag_shared.policy.document_view import Group, Reader, Viewer
from rag_shared.policy.protection import Gate
from rag_shared.tokenize import ConceptTerm, load_dictionary
from rag_shared.policy_settings import DEFAULTS

CONCEPTS = (
    Concept("CON-XX-901", "지출결의서", ("지결", "비용정산"), ("XX-FIN-901", "XX-FIN-902"), "설명", "base", "COMMON"),
    Concept("CON-XX-902", "운영 배포 승인", ("릴리즈승인",), ("XX-ENG-901",), "설명", "it_service", "COMMON"),
    Concept("CON-XX-921", "반품 처리", ("환불처리",), ("EC-001",), "설명", "ecommerce", "COMMON"),
)
HR = AuthContext(principal_type="user", status="ACTIVE", dept_code="HR", role="EMPLOYEE", active_pack="it_service",
                 snapshot_at=datetime(2026, 11, 21))
D1, D2 = date(2026, 12, 1), date(2026, 12, 2)  # 현행 판 조건의 오늘(시험 데이터에는 종료일이 없어 어느 날이든 같음)
VER_1 = UUID("00000000-0000-0000-0000-000000000001")
VER_2 = UUID("00000000-0000-0000-0000-000000000002")


def use_dictionary(concepts, fingerprint):
    load_dictionary([ConceptTerm(c.canonical_term, c.synonyms) for c in concepts], "v1.0")
    ontology._current = OntologyDictionary(fingerprint, tuple(concepts))


@pytest.fixture(autouse=True)
def dictionary():
    engine._term_tokens.cache_clear()
    use_dictionary(CONCEPTS, "v1.0:3")


def row(chunk_id, doc_id="D1", tier=1, lexemes=("지결",), **score):
    return {"chunk_id": chunk_id, "section_path": "제1조", "content": "본문", "lexemes": list(lexemes), "doc_id": doc_id,
            "title": "제목", "doc_version": "v1.0", "doc_type": "official_policy", "source_tier": tier,
            "dept_owner": "FIN", "security_level": "C", "effective_from": date(2026, 1, 1), "version_id": "ver-" + doc_id, **score}


def cfg(**kw):
    return Config(database_url="x", **kw)


_AUTO_ID = object()


def edge(rel, s, o, source_doc_id="SRC", evidence_version_id=None, assertion_id=_AUTO_ID, **cond):
    cond_json = json.dumps(cond) if cond else None
    aid = (uuid.uuid5(uuid.NAMESPACE_URL, f"{rel}:{s}:{o}:{source_doc_id}:{evidence_version_id}:{cond_json}")
           if assertion_id is _AUTO_ID else assertion_id)
    return GraphEdge(rel, s, o, cond_json, source_doc_id, evidence_version_id, aid)


def law(chunk_id, doc_code, **kw):
    """법령 조각 행. 점수 기본값: 키워드 bm25 1.0(일치), 벡터 거리 0.1(코사인 0.9, 노출 하한 위)."""
    return LawRow(
        chunk_id=chunk_id,
        doc_code=doc_code,
        title=kw.get("title", f"{doc_code} 법"),
        law_version=kw.get("law_version", "v1"),
        section_path=kw.get("section_path", f"{chunk_id} 조"),
        content=kw.get("content", "가" * 300),
        effective_from=kw.get("effective_from", date(2026, 1, 1)),
        bm25=kw.get("bm25", 1.0),
        distance=kw.get("distance", 0.1),
    )


def _strip_scores(r: dict) -> dict:
    return {k: v for k, v in r.items() if k not in ("bm25", "distance")}


class FakePorts:
    """검색 포트 4종 + DocumentStore 가짜 묶음. 호출 기록을 `calls` / `hydrate_calls` 에 남깁니다."""

    def __init__(self, keyword_rows=(), vector_rows=(), rep_rows=(), *, law_kw=(), law_vec=(), edges=(),
                 graph_docs=None, edge_sources=None, graph_targets=None, visible_docs=None,
                 visible_graph_nodes=None, hidden_docs=None, discoverable=(), drop_chunk_ids=()):
        self.calls: dict[str, tuple] = {}
        self.versions = 0  # 볼 수 있는 현행 판의 수
        self.step_calls: list[tuple] = []
        self.hydrate_calls: list[tuple] = []
        self._kw = [KeywordHit(r["chunk_id"], r["doc_id"], r.get("bm25")) for r in keyword_rows]
        self._vec = [VectorHit(r["chunk_id"], r["doc_id"], r["distance"]) for r in vector_rows]
        self._rep = [KeywordHit(r["chunk_id"], r["doc_id"], r.get("bm25")) for r in rep_rows]
        self._law_kw = list(law_kw)
        self._law_vec = list(law_vec)
        self._edges = list(edges)
        self._graph_docs = dict(graph_docs or {})
        self._edge_sources = ({e.source_doc_id: e.evidence_version_id for e in self._edges}
                              if edge_sources is None else dict(edge_sources))
        self._graph_targets = graph_targets or {}
        self._visible_docs = dict(visible_docs or {})
        self._visible_graph_nodes = set(visible_graph_nodes) if visible_graph_nodes is not None else None
        self._hidden_docs = dict(hidden_docs or {})
        self._discoverable = list(discoverable)
        self._chunks = {r["chunk_id"]: _strip_scores(r) for r in (*keyword_rows, *vector_rows, *rep_rows)
                        if r["chunk_id"] not in set(drop_chunk_ids)}

    @property
    def keyword(self):
        ports = self

        class _KW:
            async def search(self, flt, query, k):
                ports.calls["keyword"] = (flt, (query, k))
                return list(ports._kw)

            async def representative(self, flt, doc_ids, query):
                ports.calls["representative"] = (flt, (list(doc_ids), query))
                return list(ports._rep)

            async def term_stats(self, today):
                ports.calls["term_stats"] = (today,)
                return TermStats(0, {})
        return _KW()

    @property
    def vector(self):
        ports = self

        class _VEC:
            async def search(self, flt, vec, k):
                ports.calls["vector"] = (flt, (vec, k))
                return list(ports._vec)
        return _VEC()

    @property
    def laws(self):
        ports = self

        class _LAWS:
            async def keyword(self, today, query, k):
                ports.calls["law_keyword"] = (today, query, k)
                return list(ports._law_kw)

            async def vector(self, today, vec, k):
                ports.calls["law_vector"] = (today, vec, k)
                return list(ports._law_vec)
        return _LAWS()

    @property
    def graph(self):
        ports = self

        class _GRAPH:
            async def step_edges(self, flt, frontier, *, relation_type, direction, limit):
                call = (flt, list(frontier), relation_type, direction, limit)
                ports.calls["step_edges"] = call
                ports.step_calls.append(call)
                fset = set(frontier)
                matched = [
                    e for e in ports._edges
                    if e.relation_type == relation_type
                    and ((e.subject_key in fset) if direction == "out" else (e.object_key in fset))
                ]
                return matched[:limit]
        return _GRAPH()

    @property
    def store(self):
        ports = self

        class _STORE:
            async def hydrate_chunks(self, flt, chunk_ids):
                ports.calls["hydrate_chunks"] = (flt, list(chunk_ids))
                ports.hydrate_calls.append((flt, list(chunk_ids)))
                return {cid: ports._chunks[cid] for cid in chunk_ids if cid in ports._chunks}

            async def verify_assertions(self, flt, assertion_ids):
                ports.calls["verify_assertions"] = (flt, list(assertion_ids))
                wanted = set(assertion_ids)
                return {
                    e.assertion_id: e for e in ports._edges
                    if e.assertion_id is not None and e.assertion_id in wanted
                    and e.source_doc_id in ports._edge_sources
                    and (e.evidence_version_id is None or e.evidence_version_id == ports._edge_sources[e.source_doc_id])
                }

            async def visible_graph_nodes(self, scope, node_ids):
                ports.calls["visible_graph_nodes"] = (scope, list(node_ids))
                if ports._visible_graph_nodes is None:
                    return set(node_ids)
                return {d for d in node_ids if d in ports._visible_graph_nodes}

            async def graph_docs(self, flt, doc_ids):
                ports.calls["graph_docs"] = (flt, list(doc_ids))
                return {d: ports._graph_docs[d] for d in doc_ids if d in ports._graph_docs}

            async def graph_targets(self, ctx, packs, target_ids, today, *, gate):
                ports.calls["graph_targets"] = (ctx, list(packs), list(target_ids), today)
                ports.calls["graph_targets_gate"] = gate
                return ports._graph_targets

            async def visible_versions(self, flt, limit):
                ports.calls["visible_versions"] = (flt, limit)
                return [UUID(int=n) for n in range(ports.versions)][:limit]

            async def account(self, user_id):
                return None

            async def visible_docs(self, flt):
                ports.calls["visible_docs"] = (flt,)
                return dict(ports._visible_docs)

            async def hidden_docs(self, ctx, packs, today, doc_ids):
                ports.calls["hidden_docs"] = (ctx, list(packs), today, list(doc_ids))
                return dict(ports._hidden_docs)

            async def discoverable(self, ctx, packs, today):
                ports.calls["discoverable"] = (ctx, list(packs), today)
                return list(ports._discoverable)

            async def review_rows(self, ctx, packs, doc_ids, today):
                ports.calls["review_rows"] = (ctx, list(packs), list(doc_ids), today)
                return [{"doc_id": d, "doc_type": "ojt_guide", "last_verified_at": None, "source_intake_id": 1, "created_at": datetime(2026, 1, day, tzinfo=UTC), "head": ""}
                        for d, day in (("A", 5), ("B", 6))]
        return _STORE()

    def engine(self, embedder=None, config=None, *, waits=False) -> KnowledgeEngine:
        return KnowledgeEngine(self.keyword, self.vector, self.laws, self.graph, self.store,
                               embedder or Embedder(), config or cfg(), waits=waits)


class Embedder:
    def __init__(self, fail=None, sleep=0.0):
        self.fail, self.sleep, self.texts = fail, sleep, []

    def embed_query(self, text):
        self.texts.append(text)
        time.sleep(self.sleep)
        if self.fail:
            raise self.fail
        return [1.0] + [0.0] * 1023

    def embed_passages(self, texts):
        raise AssertionError


def run(eng, q, ctx=HR):
    return asyncio.run(eng.retrieve(q, default_reader(ctx), today=D1))


def test_fuse_rrf_merge_without_weight():
    kw_rows = [row("A", tier=2, bm25=3.0), row("B", lexemes=("지결", "정산"), bm25=2.0)]
    vec_rows = [row("B", distance=0.1), row("C", distance=0.3)]
    out = fuse(kw_rows, vec_rows, {"지결", "정산", "기한"}, TUNING)
    assert [c.chunk_id for c in out] == ["B", "A", "C"]  # RRF 가 다르면 표준 양식(A)이 공식 사규(C)보다 앞에 그대로
    b, a, c = out
    assert math.isclose(b.rrf, 1 / 62 + 1 / 61)  # 같은 청크는 하나로
    assert all(x.final == x.rrf for x in out)  # 공식 사규에도 곱하지 않음(7차 회신 1절)
    assert (b.bm25, b.keyword_rank, b.matched_tokens) == (2.0, 2, 2) and math.isclose(b.cosine, 0.9)
    assert math.isclose(c.rrf, 1 / 62) and c.bm25 is None and c.keyword_rank is None
    assert math.isclose(a.rrf, 1 / 61) and a.cosine is None
    assert [c.chunk_id for c in fuse(kw_rows, vec_rows, set(), tuned(candidates__results=2, fusion__rrf_k=1))] == ["B", "A"]


def test_fuse_puts_official_policy_first_only_on_tie():
    kw_rows = [row("S", tier=2, bm25=1.0), row("U", tier=2, bm25=0.5)]
    vec_rows = [row("T", distance=0.2), row("R", tier=2, distance=0.4)]
    out = fuse(kw_rows, vec_rows, set(), TUNING)
    assert out[0].rrf == out[1].rrf == 1 / 61 and out[2].rrf == out[3].rrf == 1 / 62
    # 1위 동점: 공식 사규 T 가 chunk_id 가 앞서는 표준 양식 S 보다 앞. 2위 동점(둘 다 표준 양식)은 chunk_id 순
    assert [c.chunk_id for c in out] == ["T", "S", "R", "U"]


def test_fuse_tie_survives_float_sum_order():
    # 세 채널 순위가 자리만 바뀐 X(표준 양식: 키워드 1·벡터 2·그래프 7)와 Y(공식 사규: 키워드 7·벡터 1·그래프 2)
    fill = [row(f"F{i}", tier=2, bm25=1.0) for i in range(5)]
    kw_rows = [row("X", tier=2, bm25=1.0), *fill, row("Y", bm25=1.0)]
    vec_rows = [row("Y", distance=0.1), row("X", tier=2, distance=0.2)]
    graph_rows = [fill[0], row("Y"), *fill[1:], row("X", tier=2)]
    out = fuse(kw_rows, vec_rows, set(), TUNING, graph_rows)
    x, y = (next(c for c in out if c.chunk_id == i) for i in "XY")
    assert 1 / 61 + 1 / 62 + 1 / 67 != 1 / 67 + 1 / 61 + 1 / 62  # 실수로 더하면 순서에 따라 갈림
    assert x.rrf == y.rrf and [c.chunk_id for c in out if c.chunk_id in "XY"] == ["Y", "X"]  # 동점이라 공식 사규 먼저


def test_expand_off_matches_concept_only():
    matched, kw, related = expand(["지결", "때"], list(CONCEPTS), "v1.0:3", False, 20, 5)
    assert [c.concept_id for c in matched] == ["CON-XX-901"]
    assert kw == [KeywordToken("지결", "query"), KeywordToken("때", "query")] and related == []


def test_expand_on_adds_synonyms_with_source_and_cap():
    _, kw, related = expand(["지결", "때"], list(CONCEPTS), "v1.0:3", True, 20, 5)
    assert kw[2:] == [KeywordToken("지출결의서", "canonical", "CON-XX-901"),
                      KeywordToken("비용정산", "synonym", "CON-XX-901")]  # 지결은 이미 질의에 있음
    assert related == ["XX-FIN-901", "XX-FIN-902"]
    _, kw, _ = expand(["지결"], list(CONCEPTS), "v1.0:3", True, 1, 5)
    assert [t.token for t in kw] == ["지결", "지출결의서"]


def test_spaced_term_concept_matches():
    matched, _, _ = expand(["운영배포승인", "절차"], list(CONCEPTS), "v1.0:3", False, 20, 5)
    assert [c.concept_id for c in matched] == ["CON-XX-902"]


# 맞는 개념 7개(concept_id 순). 6번째(CON-XX-965)만 연봉 → 급여(검토 재현 probe_chip.py)
SEVEN = tuple(Concept(f"CON-XX-96{i}", "급여" if i == 5 else f"용어{i}", ("연봉",) if i == 5 else ("공통약어",), (f"DOC-{i}",),
                      "설명", "base", "COMMON") for i in range(7))


def test_expand_limit_applies_to_expansion_only():
    """상한(04 v2.1 4.3 expansion_limit)은 확장 토큰·대표 사규에만. 맞은 개념(개념 칩)은 모두, None 이면 확장도 모두."""
    use_dictionary(SEVEN, "v1.0:7")
    matched, kw, related = expand(["공통약어", "연봉"], list(SEVEN), "v1.0:7", True, 20, 5)
    assert [c.concept_id for c in matched] == [f"CON-XX-96{i}" for i in range(7)]
    assert {t.concept_id for t in kw[2:]} == {f"CON-XX-96{i}" for i in range(5)} and related == [f"DOC-{i}" for i in range(5)]
    _, kw, related = expand(["공통약어", "연봉"], list(SEVEN), "v1.0:7", True, 20, None)
    assert "급여" in [t.token for t in kw] and len(related) == 7


@pytest.mark.parametrize("limit", [5, 2])
def test_retrieve_chips_all_matched_but_expands_only_the_first_limit(limit):
    """설정 `expansion.concepts` 가 찾기의 확장까지 감. 칩은 7개, 6번째 개념의 급여는 상한 5 안에 없어 확장 안 됨."""
    use_dictionary(SEVEN, "v1.0:7")
    p = FakePorts([row("K", bm25=1.0)], [], [])
    res = run(p.engine(), RetrievalQuery("공통약어 연봉", gate=Gate.READ, tuning=tuned(expansion__mode="flat", expansion__concepts=limit)))
    assert [c.concept_id for c in res.matched_concepts] == [f"CON-XX-96{i}" for i in range(7)]
    assert {t.concept_id for t in res.trace.keyword_tokens if t.concept_id} == {f"CON-XX-96{i}" for i in range(limit)}
    assert "급여" not in [t.token for t in res.trace.keyword_tokens]
    assert p.calls["representative"][1][0] == [f"DOC-{i}" for i in range(limit)]


def test_discoverable_hints_widen_with_every_matched_concept():
    """존재 공개 안내의 제목 매칭은 개념 수 상한 없이: 6번째 개념의 연봉 → 급여로 "급여 지급 규정"이 걸림."""
    use_dictionary(SEVEN, "v1.0:7")
    p = FakePorts(discoverable=TITLES)
    hints = asyncio.run(p.engine().discoverable_hints("공통약어 연봉", default_reader(HR), today=D1, tuning=TUNING))
    assert [h.doc_id for h in hints] == ["D1"]


LEVELS = (  # 등급마다 하나(A급은 적재 금지지만 들어와도 쓰지 않는지 봄)
    Concept("CON-LV-A", "가급기밀", ("가급약어",), ("DOC-A",), "설명", "base", "HR", ("HR",), "A"),
    Concept("CON-LV-B", "나급인사", ("나급약어",), ("DOC-B",), "설명", "base", "HR", ("HR",), "B"),
    Concept("CON-LV-C", "다급전사", ("다급약어",), ("DOC-C",), "설명", "base", "FIN", ("ALL_EMP",), "C"),
    Concept("CON-LV-D", "라급공개", ("라급약어",), ("DOC-D",), "설명", "base", "COMMON", ("PUBLIC",), "D"),
)
WHO = {
    "anonymous": AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime(2026, 11, 21)),
    "pending": AuthContext(principal_type="user", status="PENDING", dept_code="HR", active_pack="it_service", snapshot_at=datetime(2026, 11, 21)),
    "fin": HR.model_copy(update={"dept_code": "FIN"}),
    "hr": HR,
    "fin_hr": HR.model_copy(update={"dept_code": "FIN", "extra_depts": ["HR"]}),
    "admin": HR.model_copy(update={"dept_code": "COMMON", "role": "ADMIN"}),
}
USES = {"anonymous": "D", "pending": "D", "fin": "CD", "hr": "BCD", "fin_hr": "BCD", "admin": "CD"}


@pytest.mark.parametrize("who", WHO)
def test_retrieve_uses_only_concepts_in_the_requesters_visible_set(who):
    """경계 계약 2.7: 문서와 같은 열람 집합. 비로그인·승인 전은 D급만(C급 동의어로 확장·개념 칩 없음), 승인 사용자는 C·D 와
    소속·겸직 부서의 B급, ADMIN 은 B·C·D. A급은 누구에게도 안 씀. 대표 사규 후보도 쓴 개념에서만."""
    use_dictionary(LEVELS, "v1.0:lv")
    p = FakePorts([row("K", bm25=1.0)], [], [])
    res = run(p.engine(), RetrievalQuery("가급약어 나급약어 다급약어 라급약어", gate=Gate.READ, tuning=tuned(expansion__mode="flat")), WHO[who])
    used = [c.concept_id[-1] for c in res.matched_concepts]
    assert used == list(USES[who])
    assert {t.concept_id[-1] for t in res.trace.keyword_tokens if t.concept_id} == set(USES[who])
    assert p.calls["representative"][1][0] == [f"DOC-{x}" for x in USES[who]]


def test_discoverable_hints_widen_only_with_usable_concepts():
    """존재 공개 안내의 제목 매칭도 같은 함수로 거름: FIN 직원은 B급(HR) 동의어로 넓히지 않음."""
    use_dictionary(LEVELS, "v1.0:lv")
    p = FakePorts(discoverable=[{"doc_id": "T", "title": "나급인사 기준", "dept_name": "인사·노무", "dept_owner": "HR"}])
    hints = lambda ctx: asyncio.run(p.engine().discoverable_hints("나급약어", default_reader(ctx), today=D1, tuning=TUNING))
    assert [h.doc_id for h in hints(WHO["hr"])] == ["T"] and hints(WHO["fin"]) == []


def test_retrieve_hybrid():
    p = FakePorts([row("A", bm25=1.0)], [row("B", distance=0.2)])
    emb = Embedder()
    res = run(p.engine(embedder=emb), RetrievalQuery("지결 올릴 때 영수증은?", dept_filter=("FIN",),
                                                     doc_types=("official_policy",), gate=Gate.READ, tuning=tuned(expansion__mode="off")))
    assert emb.texts == ["지결 올릴 때 영수증은?"]  # 벡터에는 원래 질의
    assert p.calls["keyword"][1] == ("지결 때 영수증", TUNING.candidates.keyword)
    flt = p.calls["visible_versions"][0]
    assert flt.dept_filter == ("FIN",) and flt.doc_types == ("official_policy",)
    where = predicate(flt)
    assert where.text.endswith(" AND d.dept_owner = ANY($?::text[]) AND d.doc_type = ANY($?::text[])")
    assert where.args[-2:] == (["FIN"], ["official_policy"])
    assert p.calls["hydrate_chunks"][0] == flt and p.calls["vector"][0] == p.calls["keyword"][0] == replace(flt, version_ids=())  # 두 채널은 그 필터로 읽은 번호로, 채우기는 그 필터로
    assert len(p.hydrate_calls) == 1 and p.hydrate_calls[0][1] == ["A", "B"]  # hybrid 는 채우기 한 번
    assert [c.chunk_id for c in res.chunks] == ["A", "B"] and not res.status.is_fallback
    assert [c.concept_id for c in res.matched_concepts] == ["CON-XX-901"]
    assert (res.trace.keyword_hits, res.trace.vector_hits, res.trace.dict_version) == (1, 1, "v1.0")
    assert "representative" not in p.calls  # 확장 꺼짐


@pytest.mark.parametrize("embedder, config, msg", [
    (Embedder(fail=RuntimeError("down")), cfg(), "RuntimeError"),
    (Embedder(sleep=0.3), cfg(embed_timeout_s=0.05), "TimeoutError"),
    (Embedder(), cfg(vector_channel_enabled=False), None),
])
def test_retrieve_is_fallback(caplog, embedder, config, msg):
    p = FakePorts([row("A", bm25=1.0)], [row("B", distance=0.2)])
    res = run(p.engine(embedder=embedder, config=config), RetrievalQuery("지결 기한", gate=Gate.READ, tuning=TUNING))
    assert res.status.is_fallback and res.status.reason_codes == ("EMBEDDING_UNAVAILABLE",)
    assert "vector" not in p.calls and [c.chunk_id for c in res.chunks] == ["A"]
    if not config.vector_channel_enabled:
        assert embedder.texts == []
    assert all(r.exc_info is None for r in caplog.records)  # 요청마다 traceback 을 남기지 않음
    assert [(r.getMessage(), r.code) for r in caplog.records] == ([(f"임베딩 실패, 키워드 채널만 씀: {msg}", msg)] if msg else [])
    assert "down" not in "".join(r.getMessage() for r in caplog.records)  # 예외 글은 로그에 없음


def test_vector_top1_cosine_kept_outside_results():
    """결과 상한 밖으로 밀린 벡터 1위도 근거 부족 판정용 코사인으로 넘어감(R4-03)."""
    kw_rows = [row("A", bm25=2.0), row("C", bm25=1.0)]
    p = FakePorts(kw_rows, [row("B", distance=0.1), row("C", distance=0.4)])
    res = run(p.engine(), RetrievalQuery("지결 기한", gate=Gate.READ, tuning=tuned(candidates__results=1)))
    assert [c.chunk_id for c in res.chunks] == ["C"]  # 벡터 1위 B 는 결과에 없음
    assert math.isclose(res.vector_top1_cosine, 0.9)
    p = FakePorts(kw_rows, [row("B", distance=0.1)])
    assert run(p.engine(config=cfg(vector_channel_enabled=False)), RetrievalQuery("지결", gate=Gate.READ, tuning=TUNING)).vector_top1_cosine is None
    p = FakePorts(kw_rows, [])
    assert run(p.engine(), RetrievalQuery("지결", gate=Gate.READ, tuning=TUNING)).vector_top1_cosine is None  # 후보 없음


def test_hydrate_drops_stale_candidates_and_recomputes_top1_and_ranks():
    """결정 1: 원본 채우기에서 빠진 후보(권한 축소 · 지난 판 · 없는 ID)는 순위·RRF·vector_top1_cosine 에 전혀 남지 않음."""
    p = FakePorts([row("DROP_K", bm25=9.0), row("OK_K", bm25=1.0)],
                  [row("DROP_V", distance=0.01), row("OK_V", distance=0.4)],
                  drop_chunk_ids=("DROP_K", "DROP_V"))
    res = run(p.engine(), RetrievalQuery("지결 기한", gate=Gate.READ, tuning=TUNING))
    assert [c.chunk_id for c in res.chunks] == ["OK_K", "OK_V"]
    assert res.chunks[0].keyword_rank == 1 and math.isclose(res.chunks[0].rrf, 1 / 61)  # DROP_K 가 1위를 차지하지 않음
    assert math.isclose(res.vector_top1_cosine, 0.6)  # DROP_V 의 0.99 가 아니라 남은 1위 OK_V 의 0.6
    assert (res.trace.keyword_hits, res.trace.vector_hits) == (1, 1)


def test_retrieve_expansion_on_adds_related_docs():
    p = FakePorts([row("A", doc_id="XX-FIN-901", bm25=1.0)], [],
                  [row("R", doc_id="XX-FIN-902", bm25=None)])
    res = run(p.engine(), RetrievalQuery("지결 환불처리 기한", gate=Gate.READ, tuning=tuned(expansion__mode="flat")))  # 환불처리는 ecommerce 팩 개념이라 활성 팩(it_service)에서 안 맞음
    assert p.calls["keyword"][1][0] == "지결 환불처리 기한 지출결의서 비용정산"
    assert p.calls["representative"][1] == (["XX-FIN-902"], p.calls["keyword"][1][0])  # 이미 찾은 문서는 뺌
    assert [c.concept_id for c in res.matched_concepts] == ["CON-XX-901"]
    assert not hasattr(res.matched_concepts[0], "related_doc_ids")  # 권한 밖 문서 ID 를 결과에 싣지 않음
    r = next(c for c in res.chunks if c.chunk_id == "R")
    assert r.keyword_rank == 2 and r.bm25 is None  # 키워드 목록 끝에 붙음(None 을 0 으로 바꾸지 않음)
    assert [t.source for t in res.trace.keyword_tokens] == ["query"] * 3 + ["canonical", "synonym"]


def test_title_tokens_retokenized_when_fingerprint_changes():
    """같은 판(v1.0)에서 행만 늘어도(지문 v1.0:3 → v1.0:4) 존재 공개 안내가 제목을 다시 잘라 맞춤(R2-03)."""
    title = "부서 간 자료 요청 협조전 작성 지침"
    p = FakePorts(discoverable=[{"doc_id": "K", "title": title, "dept_name": "인프라", "dept_owner": "INF"}])
    hints = lambda: [h.doc_id for h in asyncio.run(p.engine().discoverable_hints("협조전", default_reader(HR), today=D1, tuning=TUNING))]
    assert hints() == ["K"]  # 질의·제목 모두 협조·전
    use_dictionary(CONCEPTS + (Concept("CON-XX-904", "협조전", ("업무협조전",), (), "설명", "base", "COMMON"),), "v1.0:4")
    assert hints() == ["K"]  # 질의가 협조전 한 토큰. 제목도 다시 잘라야 맞음


class FakePool:
    """`pool.acquire()`·`conn.transaction()`·`execute`·`fetch` 만 흉내 냄."""

    def __init__(self, rows=(), fail=None):
        self.rows, self.fail, self.executed, self.fetched = list(rows), fail, [], []

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self, **kw):
        yield

    async def execute(self, sql):
        self.executed.append(sql)

    async def fetch(self, sql, *args):
        self.fetched.append((sql, args))
        if self.fail is not None:
            raise self.fail
        return self.rows


def test_vector_channel_resorts_by_distance():
    pool = FakePool([{"chunk_id": c, "doc_id": "D1", "distance": d} for c, d in [("B", 0.3), ("A", 0.1), ("C", 0.2)]])
    flt = access_filter(default_reader(HR), ["base", "it_service"], D1, gate=Gate.READ)
    hits = asyncio.run(PgVectorIndex(pool).search(flt, [1.0] + [0.0] * 1023, 3))
    assert [h.chunk_id for h in hits] == ["A", "C", "B"]  # relaxed_order 로 어긋난 순서를 앱에서 바로잡음
    assert pool.executed == ["SET LOCAL hnsw.iterative_scan = 'relaxed_order'"]


def test_channels_break_score_ties_by_chunk_id():
    """점수가 같으면 DB 가 준 물리 순서와 상관없이 chunk_id 순(다시 적재해도 같은 순위)."""
    flt = access_filter(default_reader(HR), ["base", "it_service"], D1, gate=Gate.READ)
    kw = FakePool([{"chunk_id": c, "doc_id": "D1", "bm25": s} for c, s in [("C", 2.0), ("B", 2.0), ("D", 3.0), ("A", 1.0)]])
    assert [h.chunk_id for h in asyncio.run(PgKeywordIndex(kw).search(flt, "지결", 4))] == ["D", "B", "C", "A"]
    vec = FakePool([{"chunk_id": c, "doc_id": "D1", "distance": d} for c, d in [("C", 0.2), ("B", 0.2), ("A", 0.3)]])
    assert [h.chunk_id for h in asyncio.run(PgVectorIndex(vec).search(flt, [1.0] + [0.0] * 1023, 3))] == ["B", "C", "A"]


GRAPH_META = {  # engine.build_graph_meta 가 만든 모양(제목·소관 부서·현행 여부는 filter_graph 가 채움)
    "workflow_name": "W", "current_step": 2,
    "prev_steps": [{"step": 1, "doc_id": "A", "required_form_id": "OLD"}],
    "next_steps": [{"step": 3, "doc_id": "B", "required_form_id": "F"}, {"step": 4, "doc_id": "HIDDEN"}],
    "conflicts": [{"target_doc_id": d, "clause_pair": "x ↔ y", "priority": "document", "priority_doc_id": "SRC"} for d in ("A", "B", "HIDDEN")],
}


def seen(**docs) -> dict[str, GraphDoc]:
    """볼 수 있는 문서: 번호=(현행 여부, 제목, 소관 부서)."""
    return {doc_id: GraphDoc(*values, "C", ("ALL_EMP",)) for doc_id, values in docs.items()}


SEEN = seen(SRC=(True, "src", "COMMON"), A=(True, "a", "HR"), B=(False, "b", "FIN"), F=(True, "f", "OPS"), OLD=(False, "old", "OPS"))  # HIDDEN 은 볼 수 없음


def test_filter_graph_drops_invisible_refills_active_adds_source():
    out = filter_graph("SRC", GRAPH_META, SEEN)
    assert out == {
        "workflow_name": "W", "current_step": 2,
        # 서식 OLD 는 볼 수 있지만 현행이 아니어서 키만 빠짐
        "prev_steps": [{"step": 1, "doc_id": "A", "title": "a", "dept_code": "HR", "is_active": True, "source_doc_id": "SRC"}],
        # 단계 B 는 현행이 아니어도 볼 수 있어 남음(is_active=false). 서식 F 는 현행이라 남음
        "next_steps": [{"step": 3, "doc_id": "B", "title": "b", "dept_code": "FIN", "required_form_id": "F",
                        "is_active": False, "source_doc_id": "SRC"}],
        # 충돌은 상대가 현행일 때만: B(폐기)·HIDDEN 은 빠짐
        "conflicts": [Pair((Side("SRC", "src", "COMMON", "C", ("ALL_EMP",)), Side("A", "a", "HR", "C", ("ALL_EMP",))), ("x", "y"), "document", "SRC")],
    }
    assert "is_active" not in GRAPH_META["prev_steps"][0]  # 원본은 그대로


def _graph_of(prev: list[tuple[int, str]], current: int, following: list[tuple[int, str]], conflicts=()) -> dict:
    return {"workflow_name": "W", "current_step": current, "prev_steps": [{"step": n, "doc_id": d} for n, d in prev], "next_steps": [{"step": n, "doc_id": d} for n, d in following],
            "conflicts": [{"target_doc_id": d, "clause_pair": None, "priority": None, "priority_doc_id": None} for d in conflicts]}


@pytest.mark.parametrize("graph, hidden, numbers", [
    (([(1, "P"), (2, "Q")], 3, [(4, "R"), (5, "S")]), "R", ([1, 2], 3, [4])),   # 바로 뒤가 숨음: 5가 아니라 4
    (([(1, "P"), (2, "Q")], 3, [(4, "R"), (5, "S")]), "P", ([1], 2, [3, 4])),   # 맨 앞이 숨으면 지금 단계도 당겨짐
    (([(1, "P"), (2, "Q"), (2, "R")], 3, [(4, "S"), (4, "T")]), "PT", ([1, 1], 2, [3])),  # 같은 번호는 같은 번호로
    (([(1, "P")], 2, [(3, "S")]), "P", ([], 1, [2])),
])
def test_step_numbers_do_not_tell_that_a_document_is_hidden(graph, hidden, numbers):
    """시나리오 112줄 "존재 힌트라도 노출되면 치명적 Fail": 숨은 문서가 처음부터 없던 흐름도와 같은 번호."""
    out = filter_graph("SRC", _graph_of(*graph), seen(**{doc: (True, doc, doc) for doc in "PQRST" if doc not in hidden}))
    assert ([s["step"] for s in out["prev_steps"]], out["current_step"], [s["step"] for s in out["next_steps"]]) == numbers


def test_a_graph_with_nothing_left_is_no_graph():
    assert filter_graph("SRC", _graph_of([(1, "P")], 2, [], ["C"]), {}) is None
    out = filter_graph("SRC", _graph_of([(1, "P")], 2, [], ["C"]), seen(SRC=(True, "s", "FIN"), C=(True, "c", "HR")))
    assert (out["workflow_name"], out["current_step"], out["prev_steps"], len(out["conflicts"])) == ("", 1, [], 1)
    p = FakePorts(edges=[edge("precedes", "SRC", "HIDDEN", source_doc_id="SRC", evidence_version_id=VER_1)], graph_docs={"SRC": "W"}, edge_sources={"SRC": VER_1})
    assert asyncio.run(p.engine().procedure_graph(GraphQuery(["SRC"], gate=Gate.READ, hops=5), default_reader(HR), today=D1)) == []


def test_build_graph_meta_follows_the_refine_script_rules():
    """정제 스크립트 precompile_ontology_graph_meta 와 같은 규칙(정제본 179건 대조는 PR 본문):
    precedes 양방향 넓이 우선, 앞 단계 번호는 가장 먼 앞 기준, 순환은 한 번만, 서식은 단계 문서의 requiresForm."""
    edges = [edge("precedes", "P2", "P1"), edge("precedes", "P1", "D"), edge("precedes", "X", "D"),
             edge("precedes", "D", "N1"), edge("precedes", "N1", "D"),  # 순환
             edge("requiresForm", "N1", "FORM"), edge("conflictsWith", "D", "C", clause_pair="1 ↔ 2", priority_rule="옛 글", priority="ask_owner"),
             edge("conflictsWith", "OTHER", "D", clause_pair="z", priority_rule="z")]  # 다른 문서의 충돌은 그 문서 것
    assert build_graph_meta("D", "제목", edges, max_hops=5) == {
        "workflow_name": "제목 연계 절차", "current_step": 3,
        "prev_steps": [{"step": 1, "doc_id": "P2"}, {"step": 2, "doc_id": "N1", "required_form_id": "FORM"},
                       {"step": 2, "doc_id": "P1"}, {"step": 2, "doc_id": "X"}],
        "next_steps": [{"step": 4, "doc_id": "N1", "required_form_id": "FORM"}],
        "conflicts": [{"target_doc_id": "C", "clause_pair": "1 ↔ 2", "priority": "ask_owner", "priority_doc_id": None}]}
    assert build_graph_meta("LONE", "t", edges, max_hops=5) is None  # 단계·충돌이 없으면 그래프 없음
    chain = [edge("precedes", f"S{i}", f"S{i + 1}") for i in range(8)]
    assert [s["doc_id"] for s in build_graph_meta("S0", "t", chain, max_hops=5)["next_steps"]] == ["S1", "S2", "S3", "S4", "S5"]
    assert build_graph_meta("C", "t", [edge("conflictsWith", "C", "D", clause_pair="p", priority_rule="q")], max_hops=5)[
        "workflow_name"] == ""  # 충돌만 있으면 흐름 이름 없음(정제 스크립트와 같음)


def test_procedure_graph_reads_targets_once_and_verifies_edge_sources():
    edges = [
        edge("precedes", "A", "SRC", source_doc_id="SRC", evidence_version_id=VER_1),
        edge("precedes", "SRC", "B", source_doc_id="SRC", evidence_version_id=None),  # 근거 판 NULL 은 통과
        edge("precedes", "B", "HIDDEN", source_doc_id="SRC", evidence_version_id=VER_1),
        edge("requiresForm", "A", "OLD", source_doc_id="SRC", evidence_version_id=VER_1),
        edge("requiresForm", "B", "F", source_doc_id="SRC", evidence_version_id=VER_1),
        edge("conflictsWith", "SRC", "A", source_doc_id="SRC", evidence_version_id=VER_1, clause_pair="x ↔ y", priority="document", priority_doc_id="SRC"),
        edge("conflictsWith", "SRC", "B", source_doc_id="SRC", evidence_version_id=VER_1, clause_pair="x ↔ y", priority="document", priority_doc_id="SRC"),
        edge("conflictsWith", "SRC", "HIDDEN", source_doc_id="SRC", evidence_version_id=VER_1, clause_pair="x ↔ y", priority="document", priority_doc_id="SRC"),
        # 아래 두 명제는 원본 출처 재확인에서 걸러져야 함
        edge("precedes", "SRC", "STALE_EVIDENCE", source_doc_id="SRC", evidence_version_id=VER_2),
        edge("precedes", "SRC", "HIDDEN_SOURCE", source_doc_id="FORBIDDEN_SRC", evidence_version_id=VER_1),
    ]
    p = FakePorts(edges=edges, graph_docs={"SRC": "W"}, edge_sources={"SRC": VER_1},
                  graph_targets=SEEN)
    items = asyncio.run(p.engine().procedure_graph(GraphQuery(["SRC", "NOPE"], gate=Gate.READ, hops=5), default_reader(HR), today=D1))
    expected_meta = {**GRAPH_META, "workflow_name": "W 연계 절차"}
    assert items == [GraphItem("SRC", filter_graph("SRC", expected_meta, SEEN))]
    doc_flt, doc_ids = p.calls["graph_docs"]
    assert doc_ids == ["SRC", "NOPE"] and "current_version_id" in predicate(doc_flt).text  # 요청 문서는 현행·열람 조건
    assert p.calls["verify_assertions"][0] == doc_flt  # 명제 원본 assertion_id 를 PG 원본에서 재확인
    t_ctx, t_packs, target_ids, target_today = p.calls["graph_targets"]
    assert (t_ctx, t_packs, target_today) == (default_reader(HR), ["base", "it_service"], D1)
    assert target_ids == ["A", "B", "F", "HIDDEN", "OLD", "SRC"]  # 단계·서식·충돌 상대와 충돌이 있는 문서 자신을 한 번에(걸러진 명제 대상은 없음)


def test_graph_meta_skips_verify_assertions_when_no_edges_returned():
    p = FakePorts(edges=[], graph_docs={"SRC": "W"})
    assert asyncio.run(p.engine().procedure_graph(GraphQuery(["SRC"], gate=Gate.READ, hops=5), default_reader(HR), today=D1)) == []
    assert "step_edges" in p.calls and "verify_assertions" not in p.calls


TITLES = [{"doc_id": "D1", "title": "급여 지급 규정", "dept_name": "인사·노무", "dept_owner": "HR"},
          {"doc_id": "D2", "title": "지출결의서 작성 규정", "dept_name": "재무·회계·세무", "dept_owner": "FIN"},
          {"doc_id": "D3", "title": "보안 규정", "dept_name": "인프라", "dept_owner": "INF"}]


@pytest.mark.parametrize("who", [
    AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime(2026, 11, 21)),
    AuthContext(principal_type="system", active_pack="it_service", snapshot_at=datetime(2026, 11, 21)),
    AuthContext(principal_type="user", status="PENDING", dept_code="HR", active_pack="it_service", snapshot_at=datetime(2026, 11, 21)),
])
def test_discoverable_hints_only_for_active_users(who):
    p = FakePorts(discoverable=TITLES)
    assert asyncio.run(p.engine().discoverable_hints("지출결의서 규정", default_reader(who), today=D1, tuning=TUNING)) == []
    assert "discoverable" not in p.calls


def test_discoverable_hints_title_overlap_order_and_limit():
    p = FakePorts(discoverable=TITLES)
    hints = asyncio.run(p.engine().discoverable_hints("지출결의서 작성 규정", default_reader(HR), today=D1, tuning=tuned(display__hidden_notices=2)))
    assert hints == [DiscoverHint("D2", "지출결의서 작성 규정", "재무·회계·세무", "FIN"), DiscoverHint("D1", "급여 지급 규정", "인사·노무", "HR")]
    assert p.calls["discoverable"] == (default_reader(HR), ["base", "it_service"], D1)


def test_discoverable_hints_widen_with_synonyms_even_when_expansion_off():
    p = FakePorts(discoverable=TITLES)
    hints = lambda mode, cap=20: asyncio.run(p.engine().discoverable_hints(
        "지결 기한", default_reader(HR), today=D1, tuning=tuned(expansion__mode=mode, expansion__tokens=cap)))
    assert [h.doc_id for h in hints("off")] == [h.doc_id for h in hints("flat")] == ["D2"]  # 지결 → 지출결의서(스위치와 무관)
    assert hints("off", cap=0) == []


SPLIT = Reader(HR, Viewer((Group(("PUBLIC", "ALL_EMP"), None), Group(("HR",), ("official_policy",))), ()), frozenset())  # 종류를 나눈 규칙의 직원


def _channels(who, versions, mode="off"):
    p = FakePorts([row("A", doc_id="D1", bm25=2.0)], [row("A", doc_id="D1", distance=0.1)], rep_rows=[row("n", doc_id="N")], graph_docs={"D1": "제목"},
                  edges=[edge("precedes", "D1", "N", source_doc_id="D1")])
    p.versions = versions
    asyncio.run(p.engine().retrieve(RetrievalQuery("지결 기한", strategy="graph_hybrid", gate=Gate.READ, tuning=tuned(expansion__mode=mode)), who, today=D1))
    return p


@pytest.mark.parametrize("mode", ["off", "flat", "hierarchical"])
@pytest.mark.parametrize("who", [default_reader(HR), SPLIT], ids=["default", "split"])
@pytest.mark.parametrize("versions, by_number", [(0, True), (1000, True), (1001, False)])
def test_a_search_goes_by_the_versions_it_may_see(versions, by_number, who, mode):
    """규칙의 모양과 관계없이 볼 수 있는 판의 번호를 먼저 읽어 찾음. 1,000건을 넘으면 처음 조건으로. 채우기와 그래프에는 늘 처음 조건(그 사이 닫힌 문서가 빠지게)."""
    p = _channels(who, versions, mode)
    first, limit = p.calls["visible_versions"]
    assert (first.version_ids, limit) == (None, 1001)
    for name in ("keyword", "vector"):
        ids = p.calls[name][0].version_ids
        assert (ids is not None and len(ids) == versions) if by_number else ids is None, name
    for name in ("graph_docs", "step_edges", "verify_assertions", "representative"):
        assert p.calls[name][0] == first, name
    assert p.hydrate_calls and all(flt == first for flt, _ in p.hydrate_calls)


def test_doc_ids_reach_every_channel():
    """고른 문서(qa 5-13)는 공용 조건이라 판 번호 읽기(키워드·벡터는 그 번호로)·채우기·그래프 출처·명제·대표 청크 모두에 걸림."""
    p = FakePorts([row("A", doc_id="D1", bm25=2.0)], [row("A", doc_id="D1", distance=0.1)],
                  rep_rows=[row("n", doc_id="N")], graph_docs={"D1": "제목"},
                  edges=[edge("precedes", "D1", "N", source_doc_id="D1")])
    run(p.engine(), RetrievalQuery("지결 기한", strategy="graph_hybrid", doc_ids=("D1", "N"), gate=Gate.READ, tuning=TUNING))
    assert p.calls["keyword"][0].version_ids == p.calls["vector"][0].version_ids == ()
    for name in ("visible_versions", "hydrate_chunks", "graph_docs", "step_edges", "verify_assertions", "representative"):
        flt = p.calls[name][0]
        where = predicate(flt)
        assert flt.doc_ids == ("D1", "N") and "d.doc_id = ANY($?::text[])" in where.text and ["D1", "N"] in where.args, name


def test_graph_channel_adds_seeds_then_neighbors_as_third_list():
    edges = [
        edge("precedes", "P", "D1"), edge("precedes", "D1", "N"), edge("precedes", "D1", "D2"),
        edge("precedes", "D2", "N"), edge("precedes", "D2", "M"),
    ]
    # SQL 은 doc_id 순으로 줌. 씨앗의 대표 청크는 키워드가 가장 잘 맞는 청크(여기선 A·B)
    reps = [row("A", doc_id="D1"), row("B", doc_id="D2"), row("m", doc_id="M"), row("n", doc_id="N"), row("p", doc_id="P")]
    p = FakePorts([row("A", doc_id="D1", bm25=2.0), row("B", doc_id="D2", bm25=1.0)], [],
                  rep_rows=reps, graph_docs={"D1": "제목1", "D2": "제목2"}, edges=edges)
    eng, tuning = p.engine(config=cfg(vector_channel_enabled=False)), tuned(graph__seed_documents=2, expansion__mode="off")
    res = run(eng, RetrievalQuery("지결 기한", strategy="graph_hybrid", gate=Gate.READ, tuning=tuning))
    assert p.calls["graph_docs"][1] == ["D1", "D2"]  # 키워드·벡터 상위 문서
    # 씨앗(상위 문서 순) 다음 이웃(씨앗 순, 앞 → 뒤 단계). 씨앗끼리 이웃인 D1·D2 와 겹친 N 은 한 번만
    assert p.calls["representative"][1][0] == ["D1", "D2", "P", "N", "M"]
    assert p.calls["representative"][0] is p.calls["visible_versions"][0]  # 처음의 공용 필터
    # 결정 1: graph_hybrid 는 1차 채우기(A, B) + 2차 미채움 대표 청크만(m, n, p) — 모두 두 번
    assert [ids for _, ids in p.hydrate_calls] == [["A", "B"], ["m", "n", "p"]]
    by_id = {c.chunk_id: c for c in res.chunks}
    assert [(i, by_id[i].graph_rank) for i in "ABpnm"] == [("A", 1), ("B", 2), ("p", 3), ("n", 4), ("m", 5)]
    assert math.isclose(by_id["A"].rrf, 2 / 61) and math.isclose(by_id["p"].rrf, 1 / 63) and res.trace.graph_hits == 5
    assert [c.chunk_id for c in res.chunks][:2] == ["A", "B"]  # 씨앗이 이웃에 밀리지 않음

    p2 = FakePorts([row("A", doc_id="D1", bm25=2.0)], [], rep_rows=reps, graph_docs={"D1": "제목1"}, edges=edges)
    res = run(p2.engine(config=cfg(vector_channel_enabled=False)), RetrievalQuery("지결 기한", gate=Gate.READ, tuning=tuning))  # hybrid 는 그래프를 읽지 않음
    assert "graph_docs" not in p2.calls and "edges" not in p2.calls and res.trace.graph_hits == 0
    assert len(p2.hydrate_calls) == 1


# --- 현행 판 조건의 "오늘"(경계 계약 4.1): 부르는 쪽이 넘긴 값이 모든 포트·저장소 호출에 들어감 ----------------------------------


def test_every_engine_entry_passes_today_to_the_current_condition():
    p = FakePorts([row("A", bm25=1.0)], [row("B", distance=0.2)], rep_rows=[], graph_docs={}, discoverable=[])
    eng = p.engine()
    asyncio.run(eng.retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=TUNING), default_reader(HR), today=D1))
    assert p.calls["keyword"][0].today == D1 and p.calls["vector"][0].today == D1 and p.calls["hydrate_chunks"][0].today == D1
    assert predicate(p.calls["visible_versions"][0]).args[0] == D1  # 현행 조건이 맨 앞
    asyncio.run(eng.visible_doc_ids(["A"], default_reader(HR), today=D2, gate=Gate.READ))
    asyncio.run(eng.hidden_doc_ids(["A"], default_reader(HR), today=D2))
    asyncio.run(eng.unverified_doc_ids(["A"], default_reader(HR), today=D2, cycle=DEFAULTS["document_review_cycle"]))
    asyncio.run(eng.discoverable_hints("지결 협조전", default_reader(HR), today=D2, tuning=TUNING))
    asyncio.run(eng.procedure_graph(GraphQuery(["A"], gate=Gate.READ, hops=5), default_reader(HR), today=D2))
    assert p.calls["visible_docs"][0].today == D2
    assert p.calls["hidden_docs"][2] == D2
    assert p.calls["review_rows"][3] == D2
    assert p.calls["discoverable"][2] == D2
    assert p.calls["graph_docs"][0].today == D2


def test_the_engine_decides_which_documents_are_stale():
    """저장소는 점검 기준 행만 줌. 기준 01-05 · 01-06 + 6개월, 그날까지는 낡지 않음."""
    stale = FakePorts().engine().unverified_doc_ids(["A", "B"], default_reader(HR), today=date(2026, 7, 6), cycle=DEFAULTS["document_review_cycle"])
    assert asyncio.run(stale) == {"A"}


@pytest.mark.parametrize("call", [
    lambda e: e.retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=TUNING), default_reader(HR)),
    lambda e: e.visible_doc_ids(["A"], default_reader(HR), gate=Gate.READ),
    lambda e: e.hidden_doc_ids(["A"], default_reader(HR)),
    lambda e: e.discoverable_hints("지결", default_reader(HR), tuning=TUNING),
    lambda e: e.procedure_graph(GraphQuery(["A"], gate=Gate.READ, hops=5), default_reader(HR)),
    lambda e: e.unverified_doc_ids(["A"], default_reader(HR), cycle=DEFAULTS["document_review_cycle"]),
    lambda e: e.retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=TUNING), default_reader(HR), D1),  # 키워드로만 받음(자리 인자로는 못 넘김)
])
def test_engine_entries_require_today_as_a_keyword(call):
    """오늘(경계 계약 4.1)은 부르는 쪽이 요청마다 한 번 계산해 넘김: 기본값이 없어 빠뜨리면 TypeError(조용히 다른 날짜로 가지 않음)."""
    with pytest.raises(TypeError):
        call(FakePorts().engine())


# --- 관련 법령(참고, 경계 계약 4.15): 사내 찾기와 함께, 같은 임베딩으로, 열람·확장 없이 ----------------------------------------


class AsyncLawPorts(FakePorts):
    """사내·법령 4개 채널이 모두 양보하며 병렬로 도는지, 취소·오류 격리를 확인하는 비동기 가짜 포트 묶음."""

    def __init__(self, kw=(), vec=(), law_kw=(), law_vec=(), fail=None, delay=None):
        super().__init__(keyword_rows=kw, vector_rows=vec, law_kw=law_kw, law_vec=law_vec)
        self.events: list[tuple[str, str]] = []
        self._fail = dict(fail or {})
        self._delay = dict(delay or {})

    async def _run_channel(self, label, call_args, result):
        self.calls[label] = call_args
        self.events.append(("start", label))
        try:
            await asyncio.sleep(self._delay.get(label, 0.01))
        except asyncio.CancelledError:
            self.events.append(("cancelled", label))
            raise
        if label in self._fail:
            self.events.append(("raise", label))
            raise self._fail[label]
        self.events.append(("end", label))
        return list(result)

    @property
    def keyword(self):
        ports = self

        class _KW:
            async def search(self, flt, query, k):
                return await ports._run_channel("keyword", (flt, query, k), ports._kw)

            async def representative(self, flt, doc_ids, query):
                return []

            async def term_stats(self, today):
                return TermStats(0, {})
        return _KW()

    @property
    def vector(self):
        ports = self

        class _VEC:
            async def search(self, flt, vec, k):
                return await ports._run_channel("vector", (flt, vec, k), ports._vec)
        return _VEC()

    @property
    def laws(self):
        ports = self

        class _LAWS:
            async def keyword(self, today, query, k):
                return await ports._run_channel("law_keyword", (today, query, k), ports._law_kw)

            async def vector(self, today, vec, k):
                return await ports._run_channel("law_vector", (today, vec, k), ports._law_vec)
        return _LAWS()


def test_fuse_laws_rrf_one_chunk_per_law_top3_without_scores():
    kw = [law("A1", "LAW-A"), law("B1", "LAW-B"), law("A2", "LAW-A"), law("C1", "LAW-C"), law("D1", "LAW-D")]
    vec = [law("B1", "LAW-B"), law("A2", "LAW-A"), law("D1", "LAW-D")]
    out = engine.fuse_laws(kw, vec, TUNING, 0.21)
    # B1: 1/62+1/61, A2: 1/63+1/62, D1: 1/65+1/63, A1: 1/61, C1: 1/64 → 법령마다 가장 높은 조각(A 는 A2), 앞 3건
    assert [(x.doc_code, x.section_path) for x in out] == [("LAW-B", "B1 조"), ("LAW-A", "A2 조"), ("LAW-D", "D1 조")]
    assert len(out[0].text) == 200 and out[0].effective_from == date(2026, 1, 1)
    assert set(vars(out[0])) == {"doc_code", "title", "law_version", "section_path", "text", "effective_from"}  # 점수 필드 없음
    tie = engine.fuse_laws([law("Z", "LAW-Z"), law("Y", "LAW-Y")], [law("Y", "LAW-Y"), law("Z", "LAW-Z")], tuned(display__snippet_chars=5), 0.21)
    assert [x.doc_code for x in tie] == ["LAW-Y", "LAW-Z"]  # 점수가 같으면 조각 ID 순


def test_retrieve_finds_laws_alongside_with_one_embedding_and_unexpanded_tokens():
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)], vec=[row("B", distance=0.2)],
                      law_kw=[law("L1", "LAW-1")], law_vec=[law("L2", "LAW-2", distance=0.05)])
    emb = Embedder()
    res = run(p.engine(embedder=emb), RetrievalQuery("지결 올릴 때 영수증은?", law_min=0.21, gate=Gate.READ, tuning=tuned(expansion__mode="flat")))
    assert emb.texts == ["지결 올릴 때 영수증은?"]  # 임베딩은 한 번(사내·법령이 같이 씀)
    assert p.calls["keyword"][1] == "지결 때 영수증 지출결의서 비용정산"  # 사내는 확장
    assert p.calls["law_keyword"] == (D1, "지결 때 영수증", engine.LAW_TOP_K)  # 법령은 이번 질의 토큰만(확장 없음)
    assert p.calls["law_vector"] == (D1, emb.embed_query("x"), engine.LAW_TOP_K)
    assert [x.doc_code for x in res.related_laws] == ["LAW-2"]  # 임베딩이 있으면 키워드로만 잡힌 법령(LAW-1)은 노출 안 함(18차 2절 2)
    assert [c.chunk_id for c in res.chunks] == ["A", "B"] and math.isclose(res.vector_top1_cosine, 0.8)  # 사내 결과·코사인에 안 섞임
    starts = [i for i, (e, _) in enumerate(p.events) if e == "start"]
    first_end = next(i for i, (e, _) in enumerate(p.events) if e == "end")
    assert len(starts) == 4 and max(starts) < first_end  # 네 채널이 함께 돎(하나가 끝나기 전에 모두 시작)


def test_law_current_picks_active_versions_in_force_on_today():
    where = pg_backend.law_current(D2)
    assert where.text == ("lr.status = 'active' AND lr.effective_from <= $? AND (lr.effective_to IS NULL OR lr.effective_to >= $?)")
    assert where.args == (D2, D2)
    assert "allowed_depts" not in where.text and "knowledge_pack" not in where.text


@pytest.mark.parametrize("embedder, config", [
    (Embedder(fail=RuntimeError("down")), cfg()), (Embedder(sleep=0.3), cfg(embed_timeout_s=0.05)),
    (Embedder(), cfg(vector_channel_enabled=False)),
])
def test_laws_fall_back_to_keyword_when_embedding_is_unavailable(embedder, config):
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)], law_kw=[law("L1", "LAW-1")], law_vec=[law("L2", "LAW-2")])
    res = run(p.engine(embedder=embedder, config=config), RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=TUNING))
    assert "law_vector" not in p.calls and [x.doc_code for x in res.related_laws] == ["LAW-1"]
    assert len(embedder.texts) <= 1  # 실패해도 다시 부르지 않음


def test_laws_only_when_asked_and_same_for_every_requester():
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)], law_kw=[law("L1", "LAW-1")])
    assert run(p.engine(), RetrievalQuery("지결 기한", gate=Gate.READ, tuning=TUNING)).related_laws == []
    assert "law_keyword" not in p.calls and "law_vector" not in p.calls  # 묻지 않으면(다음 쪽 등) 찾지 않음
    anon = AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime(2026, 11, 21))
    seen = []
    for ctx in (anon, HR):
        res = asyncio.run(p.engine().retrieve(
            RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=tuned(expansion__mode="flat")), default_reader(ctx), today=D1))
        seen.append((p.calls["law_keyword"], p.calls["law_vector"], res.related_laws))
    assert seen[0] == seen[1]  # 비로그인과 승인 직원이 같은 법령 질의·결과(HR 은 지결 개념이 맞아도 법령에는 안 넣음)


@pytest.mark.parametrize("err", [
    asyncpg.exceptions.UndefinedTableError('relation "law_chunk" does not exist'),  # 표 없음(커밋된 init.sql)
    asyncpg.InterfaceError("cannot call Transaction.__aexit__(): the underlying connection is closed (law_chunk)"),  # 질의 도중 끊김
    ConnectionRefusedError("law_chunk 연결 거부"),  # 새 연결 실패(OSError)
], ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("failing", ["law_keyword", "law_vector"])
def test_law_db_error_leaves_laws_empty_and_keeps_the_internal_result(caplog, failing, err):
    """법령은 참고 칸: PG 어댑터는 DB·연결 오류를 IndexUnavailable 로 감싸고, 엔진은 이를 잡아 빈 목록·사내 결과 유지."""
    law_idx = PgLawIndex(FakePool(fail=err))
    with pytest.raises(IndexUnavailable) as caught:
        if failing == "law_keyword":
            asyncio.run(law_idx.keyword(D1, "지결", 15))
        else:
            asyncio.run(law_idx.vector(D1, [1.0] + [0.0] * 1023, 15))
    assert caught.value.__cause__ is err

    wrapped = IndexUnavailable("law_chunk unavailable")
    wrapped.__cause__ = err
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)], vec=[row("B", distance=0.2)], law_kw=[law("L1", "LAW-1")],
                      law_vec=[law("L2", "LAW-2")], fail={failing: wrapped})
    res = run(p.engine(), RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=TUNING))
    assert res.related_laws == [] and [c.chunk_id for c in res.chunks] == ["A", "B"]
    assert res.status == engine.Status()  # 새 reason_code 없음
    name = type(err).__name__
    assert [(r.getMessage(), r.code) for r in caplog.records] == [(f"관련 법령 찾기 실패, 빈 목록으로: {name}", name)]
    assert "law_chunk" not in caplog.text  # 예외 글은 남기지 않음


def test_law_bare_index_unavailable_logs_own_class(caplog):
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)], fail={"law_keyword": IndexUnavailable("secret message")})
    res = run(p.engine(), RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=TUNING))
    assert res.related_laws == [] and [c.chunk_id for c in res.chunks] == ["A"]
    assert [(r.getMessage(), r.code) for r in caplog.records] == [("관련 법령 찾기 실패, 빈 목록으로: IndexUnavailable", "IndexUnavailable")]
    assert "secret message" not in caplog.text


def test_law_non_db_error_is_not_swallowed():
    with pytest.raises(RuntimeError):
        asyncio.run(PgLawIndex(FakePool(fail=RuntimeError("코드 오류"))).keyword(D1, "지결", 15))
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)], fail={"law_keyword": RuntimeError("코드 오류")})
    with pytest.raises(RuntimeError):
        run(p.engine(), RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=TUNING))


@pytest.mark.parametrize("failing", ["keyword", "law_keyword"])
def test_a_failing_channel_cancels_the_others_and_raises_its_own_error(failing):
    """사내 채널이 실패하면(DB 오류) 남은 채널·임베딩 기다림을 취소하고 그 예외를 그대로 올림(DB 오류 처리기가 503·500 을 가름).
    법령 채널이 DB 오류가 아닌 예외로 실패해도 같음. 임베딩 뒤에 시작하는 벡터 채널들은 새로 시작되지 않음."""
    err = asyncpg.exceptions.UndefinedTableError("x") if failing == "keyword" else RuntimeError("코드 오류")
    p = AsyncLawPorts(fail={failing: err}, delay={"keyword": 0.2, "law_keyword": 0.2, failing: 0})
    eng = p.engine(embedder=Embedder(sleep=0.05))

    async def go():
        with pytest.raises(type(err)):
            await eng.retrieve(RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=TUNING), default_reader(HR), today=D1)
        await asyncio.sleep(0.4)  # 남은 작업이 돌았다면 그동안 사건이 남음
    asyncio.run(go())
    started = {label for e, label in p.events if e == "start"}
    assert "vector" not in started and "law_vector" not in started  # 임베딩이 끝나도 벡터 채널은 시작되지 않음
    assert not [label for e, label in p.events if e == "end"]  # 다른 채널은 끝까지 돌지 않고 취소됨
    assert {label for e, label in p.events if e == "cancelled"} == started - {failing}


def test_law_db_error_does_not_cancel_the_internal_vector_channel():
    """법령 키워드의 IndexUnavailable 로 법령 벡터가 취소돼도, 같은 임베딩을 기다리는 사내 벡터 채널은 끝까지 돎(shield)."""
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)], vec=[row("B", distance=0.2)],
                      fail={"law_keyword": IndexUnavailable("x")}, delay={"law_keyword": 0})
    res = run(p.engine(embedder=Embedder(sleep=0.05)), RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=TUNING))
    assert [c.chunk_id for c in res.chunks] == ["A", "B"] and not res.status.is_fallback and res.related_laws == []
    assert "law_vector" not in {label for e, label in p.events if e == "start"}


def test_fuse_laws_groups_the_parts_of_one_law_and_drops_the_part_mark_from_the_title():
    """나눈 파일(-P01·-P02)이 함께 맞아도 법령 한 칸, 남은 칸은 다른 법령. doc_code 는 맞은 부분 그대로, 제목은 끝 (n/m) 만 뗌."""
    kw = [law("A1", "LAW-API-100-P01", title="[법령 원문] 가법 (1/2)"),
          law("A2", "LAW-API-100-P02", title="[법령 원문] 가법 (2/2)"),
          law("B1", "LAW-API-ADM-200-P01", title="[행정규칙·고시] 나 고시 (1/3)"),
          law("C1", "LAW-API-300-P01", title="[법령 원문] 다법"),
          law("D1", "LAW-API-1000-P01", title="[법령 원문] 라법")]
    out = engine.fuse_laws(kw, None, TUNING, 0.21)  # 키워드만(묶기 · 제목만 봄)
    assert [(x.doc_code, x.title) for x in out] == [("LAW-API-100-P01", "[법령 원문] 가법"), ("LAW-API-ADM-200-P01", "[행정규칙·고시] 나 고시"),
                                                    ("LAW-API-300-P01", "[법령 원문] 다법")]
    # 뒷부분이 더 잘 맞으면 그 부분의 코드 · 조각이 나옴. 코드 끝 숫자만 같은 다른 법령(100 ↔ 1000)은 따로
    out = engine.fuse_laws([kw[1], kw[0], kw[4]], None, TUNING, 0.21)
    assert [(x.doc_code, x.section_path) for x in out] == [("LAW-API-100-P02", "A2 조"), ("LAW-API-1000-P01", "D1 조")]


def test_a_failing_channel_also_stops_the_embedding_wait(caplog):
    """채널이 먼저 실패하면 임베딩 기다림도 취소: 그 뒤 임베딩이 실패해도 끝난 요청의 로그('임베딩 실패')가 남지 않음."""
    p = AsyncLawPorts(fail={"keyword": asyncpg.exceptions.UndefinedTableError("x")}, delay={"keyword": 0})
    eng = p.engine(embedder=Embedder(sleep=0.1, fail=RuntimeError("down")))

    async def go():
        with pytest.raises(asyncpg.exceptions.UndefinedTableError):
            await eng.retrieve(RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=TUNING), default_reader(HR), today=D1)
        await asyncio.sleep(0.3)  # 임베딩 스레드가 끝나 실패할 때까지
    asyncio.run(go())
    assert not [r for r in caplog.records if r.getMessage().startswith("임베딩 실패")]


def test_channels_use_their_own_top_k():
    """사내 키워드·벡터는 설정의 K, 법령 채널은 LAW_TOP_K(15). 서로 바뀌지 않음."""
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)])
    run(p.engine(), RetrievalQuery("지결 기한", law_min=0.21, gate=Gate.READ, tuning=tuned(candidates__keyword=7, candidates__vector=9)))
    assert (p.calls["keyword"][2], p.calls["vector"][2]) == (7, 9)
    assert (p.calls["law_keyword"][2], p.calls["law_vector"][2]) == (engine.LAW_TOP_K, engine.LAW_TOP_K) == (15, 15)


def test_fuse_laws_shows_only_laws_with_a_vector_chunk_at_or_above_the_floor():
    """관련 법령 노출 하한(18차 회신 2절 2): 벡터 채널에서 코사인(1 - 거리)이 하한 이상인 조각이 있는 법령만, 순서는 RRF.
    키워드로만 잡힌 법령 · 하한 아래 법령은 빠지고, 넘는 법령이 없으면 빈 목록. 경계: 하한과 같으면 나옴, 바로 아래면 빠짐."""
    kw = [law("A1", "LAW-A"), law("B1", "LAW-B"), law("C1", "LAW-C")]
    vec = [law("B1", "LAW-B", distance=0.75), law("C1", "LAW-C", distance=0.7500001), law("D1", "LAW-D", distance=0.5)]
    assert [x.doc_code for x in engine.fuse_laws(kw, vec, TUNING, 0.25)] == ["LAW-B", "LAW-D"]  # 1-0.75 = 0.25 정확히(같으면 나옴)
    assert engine.fuse_laws(kw, [law("X", "LAW-X", distance=0.99)], TUNING, 0.25) == []  # 관련 없는 질의: 넘는 법령 없음
    assert engine.fuse_laws(kw, [], TUNING, 0.25) == []  # 벡터 채널은 돌았지만 후보가 없으면 키워드만으로 내지 않음
    # 기본값 0.21 둘레(1 - 거리 는 소수 계산이라 0.21 정확히는 만들 수 없어 바로 위 · 아래로)
    near = [law("U", "LAW-U", distance=0.789), law("V", "LAW-V", distance=0.791)]  # 코사인 0.211 · 0.209
    assert [x.doc_code for x in engine.fuse_laws([], near, TUNING, 0.21)] == ["LAW-U"]
    # 나눈 파일(-Pnn): 한 부분이라도 하한 위면 그 법령은 후보, 칸은 RRF 가 가장 높은 부분
    parts = [law("P1", "LAW-API-9-P01", distance=0.95), law("P2", "LAW-API-9-P02", distance=0.3)]
    assert [x.doc_code for x in engine.fuse_laws([parts[0]], parts, TUNING, 0.21)] == ["LAW-API-9-P01"]


def test_fuse_laws_without_embedding_shows_only_keyword_matches():
    """임베딩이 없어 벡터 채널을 못 돌면(None) 키워드 일치 점수 > 0 인 법령만."""
    kw = [law("A1", "LAW-A", bm25=2.0), law("B1", "LAW-B", bm25=0.0), law("C1", "LAW-C", bm25=None)]
    assert [x.doc_code for x in engine.fuse_laws(kw, None, TUNING, 0.21)] == ["LAW-A"]
    assert engine.fuse_laws([], None, TUNING, 0.21) == []


def test_the_law_floor_comes_with_each_question():
    """노출 하한은 엔진이 붙잡아 두지 않고 부르는 쪽이 요청마다 넘김(회사 설정 `answer_evidence.similarity_min`)."""
    p = AsyncLawPorts(kw=[row("A", bm25=1.0)], law_kw=[law("L1", "LAW-1")], law_vec=[law("L1", "LAW-1", distance=0.6)])
    eng = p.engine()
    assert [x.doc_code for x in run(eng, RetrievalQuery("지결 기한", law_min=0.3, gate=Gate.READ, tuning=TUNING)).related_laws] == ["LAW-1"]
    assert run(eng, RetrievalQuery("지결 기한", law_min=0.5, gate=Gate.READ, tuning=TUNING)).related_laws == []  # 코사인 0.4 < 0.5
    with pytest.raises(TypeError):
        asyncio.run(eng.find_laws(engine.LawQuery("지결 기한", pack="it_service", on=D1, k=5)))  # 조문 찾기에도 기본값이 없음


def test_pg_law_vector_widens_hnsw_only_for_laws():
    """법령 벡터 PG 어댑터만 SET LOCAL hnsw.ef_search = 200(계획 3.1·4G). 부를 때마다 값으로 계획을 짜는 것은 키워드 둘과 법령 벡터."""
    flt = access_filter(default_reader(HR), ["base", "it_service"], D1, gate=Gate.READ)
    vec = [1.0] + [0.0] * 1023
    law_vec_pool = FakePool([])
    asyncio.run(PgLawIndex(law_vec_pool).vector(D1, vec, 15))
    assert pg_backend.LAW_EF_SEARCH == 200
    assert law_vec_pool.executed == [
        "SET LOCAL hnsw.iterative_scan = 'relaxed_order'; SET LOCAL plan_cache_mode = 'force_custom_plan'; SET LOCAL hnsw.ef_search = 200"]

    internal_vec_pool = FakePool([])
    asyncio.run(PgVectorIndex(internal_vec_pool).search(flt, vec, 20))
    assert internal_vec_pool.executed == ["SET LOCAL hnsw.iterative_scan = 'relaxed_order'"]

    kw_pool, law_kw_pool = FakePool([]), FakePool([])
    asyncio.run(PgKeywordIndex(kw_pool).search(flt, "지결", 20))
    asyncio.run(PgLawIndex(law_kw_pool).keyword(D1, "지결", 15))
    assert kw_pool.executed == law_kw_pool.executed == ["SET LOCAL plan_cache_mode = 'force_custom_plan'"]


def test_derive_gate_propagates_across_retrieve_visible_docs_and_procedure_graph():
    ev = UUID(int=99)
    edges = [GraphEdge("precedes", "SRC", "STEP", "{}", "SRC", ev, UUID(int=101)),
             GraphEdge("conflictsWith", "SRC", "CONF", '{"clause_pair":"a","priority_rule":"b"}', "SRC", ev, UUID(int=102))]
    p = FakePorts(
        keyword_rows=[row("SRC-1", "SRC", bm25=2.0)],
        vector_rows=[row("SRC-1", "SRC", distance=0.1)],
        rep_rows=[row("SRC-1", "SRC"), row("STEP-1", "STEP")],
        edges=edges,
        graph_docs={"SRC": "출처"},
        edge_sources={"SRC": ev},
        graph_targets=seen(STEP=(True, "단계", "HR"), CONF=(True, "충돌", "HR")),
        visible_docs={"SRC": "B"},
    )
    eng = p.engine()
    asyncio.run(eng.retrieve(RetrievalQuery("지결", strategy="graph_hybrid", gate=Gate.DERIVE, tuning=TUNING), default_reader(HR), today=D1))
    for key in ("keyword", "vector", "hydrate_chunks", "graph_docs", "step_edges", "verify_assertions", "representative"):
        assert p.calls[key][0].scope.derive, key

    asyncio.run(eng.visible_doc_ids(["SRC"], default_reader(HR), today=D1, gate=Gate.DERIVE))
    assert p.calls["visible_docs"][0].scope.derive

    asyncio.run(eng.procedure_graph(GraphQuery(["SRC"], gate=Gate.DERIVE, hops=5), default_reader(HR), today=D1))
    assert p.calls["graph_docs"][0].scope.derive
    assert p.calls["step_edges"][0].scope.derive
    assert p.calls["verify_assertions"][0].scope.derive
    assert p.calls["graph_targets_gate"] is Gate.DERIVE

    asyncio.run(eng.procedure_graph(GraphQuery(["SRC"], gate=Gate.READ, hops=5), default_reader(HR), today=D1))
    assert p.calls["graph_docs"][0].scope.derive is False
    assert p.calls["graph_targets_gate"] is Gate.READ


def test_engine_caches_embedder_signature_at_init(monkeypatch):
    """P3-3: `inspect.signature` 는 `KnowledgeEngine.__init__` 에서 1회만 호출되고 요청마다 반복되지 않습니다."""
    import rag_api.knowledge_engine.engine as eng_mod

    use_dictionary((), "v1.0:0")
    p = FakePorts(keyword_rows=[row("A", doc_id="D1", bm25=2.0)], vector_rows=[row("B", doc_id="D2", distance=0.1)])
    eng = p.engine()

    def fail_signature(*args, **kwargs):
        raise AssertionError("inspect.signature must not be called per request")

    monkeypatch.setattr(eng_mod.inspect, "signature", fail_signature)
    res = asyncio.run(eng.retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=TUNING), default_reader(HR), today=D1))
    assert [c.chunk_id for c in res.chunks] == ["A", "B"]


# ---- 찾기의 최소 시간

class Clock:
    """`engine` 이 보는 가짜 단조 시계. 기다린 만큼 나아감."""

    def __init__(self, monkeypatch):
        self.now, self.waited, real = 100.0, [], asyncio.sleep
        monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: self.now))

        async def sleep(seconds, result=None):
            if seconds:
                self.waited.append(round(seconds, 6))
                self.now += seconds
            return await real(0, result)
        monkeypatch.setattr(engine.asyncio, "sleep", sleep)


def timed(clock, takes_ms, least_ms, *, fail=None, waits=True):
    """키워드 색인이 `takes_ms` 걸리고 임베딩은 멈춘 찾기. (걸린 ms, 기다린 초)."""
    class Slow:
        async def search(self, flt, query, k):
            clock.now += takes_ms / 1000
            if fail:
                raise fail
            return []
    ports = FakePorts()
    eng = KnowledgeEngine(Slow(), ports.vector, ports.laws, ports.graph, ports.store, Embedder(fail=RuntimeError("down")), cfg(), waits=waits)
    clock.waited.clear()
    started = clock.now
    try:
        asyncio.run(eng.retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=tuned(min_ms=least_ms, expansion__mode="off")), default_reader(HR), today=D1))
    except IndexUnavailable:
        pass
    return round((clock.now - started) * 1000, 3), list(clock.waited)


def test_searches_take_the_same_time_whatever_the_hidden_documents_hold(monkeypatch):
    """임베딩이 멈춘 동안: 어디에도 없는 낱말(1ms)과 볼 수 없는 문서에만 많은 낱말(41ms)."""
    clock = Clock(monkeypatch)
    assert timed(clock, 1, 200) == (200, [0.199]) and timed(clock, 41, 200) == (200, [0.159])
    assert timed(clock, 200, 200) == (200, []) and timed(clock, 350, 200) == (350, [])  # 오래 걸린 찾기는 더 늦추지 않음
    assert timed(clock, 1, 200, waits=False) == (1, [])  # 시험과 평가만


@pytest.mark.parametrize("takes_ms, waited, over", [(10, [0.49], 0), (700, [], 1)])
def test_the_archive_search_waits_the_same_way(monkeypatch, takes_ms, waited, over):
    """이전 자료도 볼 수 없는 판의 낱말이 걸린 시간으로 드러나지 않게. 가리지 못한 찾기는 셈."""
    clock, counted = Clock(monkeypatch), []
    monkeypatch.setattr(pg_backend, "time", engine.time)
    monkeypatch.setattr(engine.metrics, "search_over_min", lambda: counted.append(1))

    async def search(*args, **kwargs):
        clock.now += takes_ms / 1000
        return "찾은 것"
    monkeypatch.setattr("rag_api.search.archive.search", search)
    for waits in (True, False):
        found = asyncio.run(pg_backend.PgArchiveSearch(None, waits=waits).search(ArchiveQuery(None, "t", tuning=TUNING, today=D1), default_reader(HR)))
        assert found == "찾은 것" and (clock.waited, len(counted)) == (waited, over)


def test_a_failed_search_does_not_wait(monkeypatch):
    assert timed(Clock(monkeypatch), 1, 200, fail=IndexUnavailable("down")) == (1, [])


def test_a_cancelled_search_stops_waiting_at_once():
    async def go():
        ports = FakePorts()
        task = asyncio.ensure_future(ports.engine(waits=True).retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=tuned(min_ms=60_000)), default_reader(HR), today=D1))
        await asyncio.sleep(0.05)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    asyncio.run(go())


def test_fuse_ignores_zero_weight_channels():
    """가중치가 0인 채널은 직접 `fuse()`를 호출해도 결과에 섞이거나 순위를 덮지 않음."""
    kw = [row("K1", bm25=1.0)]
    extra = [row("Z1", bm25=9.0)]
    zero = tuned(fusion__expansion=0.0, fusion__related_documents=0.0, fusion__graph=0.0)
    out = engine.fuse(kw, [], {"지결"}, zero, graph_rows=extra, expansion_rows=extra, related_rows=extra)
    assert [c.chunk_id for c in out] == ["K1"]


def test_related_laws_failure_records_law_fallback_metric(monkeypatch):
    """문서 검색 중 관련 법령 조회가 `IndexUnavailable`로 떨어질 때도 `law` 폴백 지표를 기록함."""
    hits = []
    monkeypatch.setattr(engine.metrics, "search_fallback", lambda reason: hits.append(reason))
    ports = FakePorts()
    eng = ports.engine(waits=False)

    async def fail_law(*_a, **_kw):
        raise IndexUnavailable("law down")

    eng.laws.keyword = fail_law
    res = asyncio.run(eng.retrieve(RetrievalQuery("지결", gate=Gate.READ, tuning=TUNING, law_min=0.2), default_reader(HR), today=D1))
    assert res.related_laws == [] and "law" in hits


def test_build_search_forwards_waits_to_archive_when_age_backend():
    """AGE 그래프 백엔드에서도 `build_search(..., waits=False)`가 `PgArchiveSearch.waits`를 유지함."""
    bundle = pg_backend.build_search(None, None, Config(database_url="postgresql://unused", graph_backend="age"), waits=False)
    assert bundle.archive.waits is False and bundle.engine.waits is False
