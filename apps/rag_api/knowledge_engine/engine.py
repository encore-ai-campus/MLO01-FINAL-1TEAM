"""찾기 `retrieve`·존재 공개 안내·협업 그래프(설계 §3·§4·§5, 계획 3.4~3.6, 검색 포트·어댑터 계획 3~4절)."""
import asyncio
import inspect
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date
from fractions import Fraction
from functools import lru_cache

from rag_api.knowledge_engine.acl import (AccessFilter, SearchCriteria, access_filter, active_packs,
                                          authorization_scope, hidden_predicate, usable_concepts)
from rag_api.knowledge_engine.failures import attempt
from rag_api.knowledge_engine.graph import _referenced_ids, _step_doc_ids, build_graph_meta, collect_graph_edges, filter_graph
from rag_api.knowledge_engine.laws import LAW_TOP_K, LawQuery, fuse_laws, rank_laws
from rag_api.knowledge_engine import ranking
from rag_api.knowledge_engine.ports import (Embedder, EmbedEgress, GraphStore, IndexUnavailable, KeywordHit, KeywordIndex,
                                            LawIndex, LawRow, VectorHit, VectorIndex)
from rag_api.knowledge_engine.types import (DiscoverHint, DocMeta, GraphItem, GraphQuery, GraphSeed, KeywordToken,
                                            MatchedConcept, RelatedLaw, RetrievalQuery, RetrievalResult, RetrievedChunk,
                                            Status, Trace)
from rag_api.settings import ontology
from rag_api.settings.ontology import Concept
from rag_api.shared.config import Config
from rag_shared import metrics
from rag_shared.embedding import is_unanswered
from rag_shared.policy.document_view import Reader
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.policy_settings.search_tuning import SearchTuning
from rag_shared.review_cycle import review_overdue
from rag_shared.server_state import ServerState
from rag_shared.tokenize import current_dict_version, tokenize_ko

log = logging.getLogger(__name__)
# 볼 수 있는 판이 이만큼까지면 번호를 먼저 읽어 찾음(까닭은 `_by_version`). 같은 답을 얻는 두 방법 가운데 고르는 값이라 회사 설정이 아님(941건까지 번호가 빠르거나 비슷, 실측)
FEW_VERSIONS = 1000


@lru_cache(maxsize=4096)
def _term_tokens(term: str, fingerprint: str | None) -> tuple[str, ...]:
    """사전 용어의 토큰. 사전 지문(판·행 수)이 바뀌면 다시 자름."""
    return tuple(tokenize_ko(term))


def expand(tokens: list[str], concepts: list[Concept], fingerprint: str | None, enabled: bool, cap: int, limit: int | None
           ) -> tuple[list[Concept], list[KeywordToken], list[str]]:
    """맞은 개념(전부, 개념 칩), 키워드 채널 토큰(출처 포함), 대표 사규 후보 문서.

    개념은 대표어·동의어 중 하나의 토큰이 모두 질의 토큰에 있으면 맞은 것입니다.
    동의어 확장과 대표 사규는 `enabled` 일 때만(근거 부족 기준값을 확장 없이 쟀음, 계획 3.4 2번), 맞은 개념 중 앞 `limit` 개에서만
    (04 v2.1 4.3 `LIMIT :expansion_limit`, None 이면 모두). `cap` 은 더하는 토큰 수 상한입니다.
    """
    qset = set(tokens)
    matched = [c for c in concepts
               if any((tt := _term_tokens(t, fingerprint)) and set(tt) <= qset for t in (c.canonical_term, *c.synonyms))]
    kw = [KeywordToken(t, "query") for t in tokens]
    related: list[str] = []
    if enabled:
        seen = set(tokens)
        for c in matched[:limit]:
            for i, term in enumerate((c.canonical_term, *c.synonyms)):
                for t in _term_tokens(term, fingerprint):
                    if t not in seen and len(kw) - len(tokens) < cap:
                        seen.add(t)
                        kw.append(KeywordToken(t, "canonical" if i == 0 else "synonym", c.concept_id))
            related += [d for d in c.related_doc_ids if d not in related]
    return matched, kw, related


def fuse(keyword_rows: list, vector_rows: list, kw_tokens: set[str], tuning: SearchTuning, graph_rows: list | None = None,
         *, expansion_rows: list | None = None, related_rows: list | None = None) -> list[RetrievedChunk]:
    """RRF 로 합치고 같은 청크는 하나로, 점수가 같으면 공식 사규를 앞에 두어 상위 N 개.
    점수는 분수로 더해 정확히 견줌: 실수로 더하면 순서에 따라 같은 점수가 갈림. 비중은 회사가 적은 십진수 그대로 읽음."""
    found: dict[str, RetrievedChunk] = {}
    score: dict[str, Fraction] = {}
    fusion = tuning.fusion

    def get(r) -> RetrievedChunk:
        if r["chunk_id"] not in found:
            doc = DocMeta(r["doc_id"], r["title"], r["doc_version"], r["doc_type"], r["source_tier"],
                          r["dept_owner"], r["effective_from"], r["version_id"], r.get("security_level"))
            found[r["chunk_id"]] = RetrievedChunk(r["chunk_id"], r["section_path"], r["content"], list(r["lexemes"]),
                                                  doc, matched_tokens=len(kw_tokens & set(r["lexemes"])))
        return found[r["chunk_id"]]

    def ranked(rows: list | None, weight: float):
        if not weight:
            return
        share = Fraction(str(weight))
        for rank, r in enumerate(rows or [], 1):
            score[r["chunk_id"]] = score.get(r["chunk_id"], 0) + share / (fusion.rrf_k + rank)
            yield rank, r, get(r)

    for rank, r, ch in ranked(keyword_rows, fusion.keyword):
        ch.bm25, ch.keyword_rank = r["bm25"], rank
    for rank, r, ch in ranked(expansion_rows, fusion.expansion):
        if ch.keyword_rank is None:  # 원본 Lane 1 우선 기록(미등장 청크만 Lane 2 값 보충)
            ch.bm25, ch.keyword_rank = r["bm25"], rank
    for _, r, ch in ranked(related_rows, fusion.related_documents):
        if ch.keyword_rank is None and ch.bm25 is None:
            ch.bm25 = r["bm25"]
    for rank, r, ch in ranked(vector_rows, fusion.vector):
        ch.cosine = 1 - r["distance"]
        ch.vector_rank = rank
    for rank, _, ch in ranked(graph_rows, fusion.graph):
        ch.graph_rank = rank
    for chunk_id, ch in found.items():
        ch.rrf = ch.final = float(score[chunk_id])  # final: 개념 일치 가산점 자리(값 대기, F13)
    # 07 공식 사규 우선(2차 R1 → 7차 회신 1절: 동점일 때만): 곱하지 않고 RRF 가 같을 때만 source_tier 1 을 앞에.
    # benchmark 는 우선순위가 아니라 기본 검색에서 뺌
    return sorted(found.values(), key=lambda c: (-score[c.chunk_id], c.doc.source_tier != 1, c.chunk_id))[: tuning.candidates.results]


async def gather_or_cancel(*aws):
    """asyncio.gather 와 같되, 하나가 실패하면 나머지를 취소하고 그 예외를 그대로 올림(남은 채널 질의가 끝까지 돌지 않게).
    TaskGroup 은 ExceptionGroup 으로 싸서 DB 오류 처리기(503·500 구분)와 맞지 않아 쓰지 않음."""
    tasks = [asyncio.ensure_future(a) for a in aws]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        raise


async def wait_out(started: float, least_ms: int) -> None:
    """`started`(단조 시계)부터 적어도 `least_ms` 가 지난 때까지 기다림. 색인을 점수 순서로 읽는 찾기는 볼 수 없는 문서에 많은 낱말일수록
    오래 걸려, 그 시간으로 못 보는 문서의 낱말을 짐작하지 못하게 함. 이보다 오래 걸린 찾기는 가리지 못해 횟수를 셈."""
    if (left := started + least_ms / 1000 - time.monotonic()) > 0:
        await asyncio.sleep(left)
    else:
        metrics.search_over_min()


async def _timed(ms: dict[str, int], step: str, call):
    """`call` 을 기다리고 걸린 시간을 `ms[step]` 에 적음."""
    started = time.monotonic()
    try:
        return await call
    finally:
        ms[step] = round((time.monotonic() - started) * 1000)


def _accepts_egress_kwarg(embedder: Embedder) -> bool:
    """`Embedder.embed_query` 가 `egress` 키워드를 받는지 초기화 시 1회만 판별합니다."""
    embed_fn = getattr(embedder, "embed_query", None)
    if embed_fn is None:
        return False
    try:
        params = inspect.signature(embed_fn).parameters
    except (TypeError, ValueError):
        return False
    return "egress" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


class KnowledgeEngine:
    def __init__(self, keyword: KeywordIndex, vector: VectorIndex, laws: LawIndex, graph: GraphStore,
                 store, embedder: Embedder, cfg: Config, *, waits: bool = True):
        """`waits=False` 는 찾기의 최소 시간을 끔: 시험과 걸린 시간을 재는 평가만 씀(환경 변수와 관리 API 로는 닿지 않음)."""
        self.keyword = keyword
        self.vector = vector
        self.laws = laws
        self.graph = graph
        self.store = store
        self.embedder = embedder
        self.cfg = cfg
        self.waits = waits
        self.server: ServerState | None = None  # 임베딩을 돌리는 엔진의 상태. 앱이 넣음
        self._embedder_accepts_egress = _accepts_egress_kwarg(embedder)

    async def retrieve(self, q: RetrievalQuery, who: Reader, *, today: date) -> RetrievalResult:
        """`today`(한국 날짜)는 현행 판 조건의 "오늘". 부르는 쪽이 요청마다 한 번 계산해 배지와 같은 값을 넘김(기본값 없음: 빠뜨리면 TypeError).
        빨리 끝나도 `tuning.min_ms` 는 걸림(`wait_out`). 기다리는 동안 DB 연결을 쥐지 않고, 실패는 기다리지 않음."""
        started = time.monotonic()
        result = await self._retrieve(q, who, today)
        result.trace.ms["total"] = round((time.monotonic() - started) * 1000)  # 기다린 시간은 뺌
        metrics.stages(result.trace.ms)
        if self.waits:
            await wait_out(started, q.tuning.min_ms)
        return result

    async def _retrieve(self, q: RetrievalQuery, who: Reader, today: date) -> RetrievalResult:
        tuning, fusion = q.tuning, q.tuning.fusion
        packs = active_packs(who.ctx, q.include_benchmark)
        flt = access_filter(who, packs, today, dept_filter=q.dept_filter, doc_types=q.doc_types,
                            doc_ids=q.doc_ids, gate=q.gate)

        # 첫 await 전까지 토큰화·확장을 끝내 사전이 중간에 바뀌어도 한 판으로 처리
        dict_version = current_dict_version()
        dictionary = ontology.current()
        tokens = tokenize_ko(q.text)
        concepts = usable_concepts(who, dictionary.concepts, packs)
        matched, kw_tokens, related = expand(tokens, concepts, dictionary.fingerprint, tuning.expansion.mode != "off",
                                             tuning.expansion.tokens, tuning.expansion.concepts)
        # 비중이 0 인 채널은 부르지도 합치지도 않음(그래프는 아래에서)
        hierarchical = tuning.expansion.mode == "hierarchical"
        if hierarchical and not fusion.expansion:
            kw_tokens = kw_tokens[: len(tokens)]
        if hierarchical and not fusion.related_documents:
            related = []
        orig_query = " ".join(tokens)
        query = " ".join(t.token for t in kw_tokens)
        exp_only_query = " ".join(t.token for t in kw_tokens if t.source != "query") if hierarchical else ""

        # 질의 임베딩은 한 번: 사내 벡터 채널과 법령 찾기가 같은 것을 기다림. 법령은 사내 채널과 함께 돎
        # law_text 가 따로 주어지면(멀티턴 rule_rewrite 폴백) 법령 검색만 원 질문 텍스트·임베딩을 씀
        ms: dict[str, int] = {}
        sent: list[str] = []

        def record_embed(what: str) -> None:
            sent.append(what)
            if q.on_embed is not None:
                q.on_embed(what)

        vec = asyncio.ensure_future(_timed(ms, "embed", self._embed(q.text, record_embed, pack=who.ctx.active_pack, question_text=q.question_text)))
        law_query = orig_query if q.law_text is None else " ".join(tokenize_ko(q.law_text))
        law_vec = (
            vec
            if (q.law_min is None or q.law_text is None)
            else asyncio.ensure_future(self._embed(q.law_text, record_embed, pack=who.ctx.active_pack))
        )
        exp_hits: list[KeywordHit] = []
        related_hits: list[KeywordHit] = []
        try:
            found = await _timed(ms, "versions", self._by_version(flt))  # 후보를 찾는 조건. 채우기와 그래프는 `flt`
            if hierarchical:
                (keyword_hits, _), exp_hits, related_hits, vector_hits, laws = await gather_or_cancel(
                    _timed(ms, "keyword", self._keyword(found, orig_query, [], tuning.candidates.keyword)),
                    (self._keyword_lane("확장 질의 키워드 검색 실패, 원본 결과만 씀",
                                        self.keyword.search, found, exp_only_query, tuning.candidates.keyword)
                     if exp_only_query else asyncio.sleep(0, [])),
                    (self._keyword_lane("대표 사규 조회 실패, 키워드 결과만 씀",
                                        self.keyword.representative, found, related, orig_query)
                     if related else asyncio.sleep(0, [])),
                    _timed(ms, "vector", self._vector(vec, found, tuning.candidates.vector)),
                    self._laws(law_query, law_vec, today, q) if q.law_min is not None else asyncio.sleep(0, []),
                )
                partial = None in (exp_hits, related_hits)
                # 확장 · 대표 사규는 원본을 돕는 몫: 그 목록만 비우고 폴백으로 표시. 원본이 죽으면 평면 모드처럼 채널 실패(벡터만)
                if keyword_hits is None:
                    exp_hits = related_hits = None
                exp_hits, related_hits = exp_hits or [], related_hits or []
            else:
                (keyword_hits, partial), vector_hits, laws = await gather_or_cancel(
                    _timed(ms, "keyword", self._keyword(found, query, related, tuning.candidates.keyword)),
                    _timed(ms, "vector", self._vector(vec, found, tuning.candidates.vector)),
                    self._laws(law_query, law_vec, today, q) if q.law_min is not None else asyncio.sleep(0, []))
        finally:
            vec.cancel()  # 다 끝났으면 아무 일 없음. 실패·취소면 임베딩 기다림을 멈춤
            if law_vec is not vec:
                law_vec.cancel()
        keyword_failed = keyword_hits is None
        vector_failed = vector_hits is None
        if keyword_failed and vector_failed:
            raise IndexUnavailable("모든 검색 채널을 사용할 수 없습니다")
        # 결정 3 (가): OpenAPI ReasonCode enum 동결 유지. 키워드 폴백은 is_fallback=True + 구조화 로그(search.keyword_fallback)로만 기록
        status = Status(any((partial, keyword_failed, vector_failed)), ("EMBEDDING_UNAVAILABLE",) if vector_failed else ())
        keyword_hits, vector_hits = keyword_hits or [], vector_hits or []

        # 결정 1 (가): 후보는 PG 원본에서 열람·현행 조건을 다시 걸어 채우고, 통과한 것만으로 순위·점수·vector_top1_cosine 을 셈
        candidate_ids = list(dict.fromkeys([
            *(h.chunk_id for h in keyword_hits),
            *(h.chunk_id for h in exp_hits),
            *(h.chunk_id for h in related_hits),
            *(h.chunk_id for h in vector_hits),
        ]))
        hydrated = await _timed(ms, "hydrate", self.store.hydrate_chunks(flt, candidate_ids)) if candidate_ids else {}
        keyword_rows = [{**hydrated[h.chunk_id], "bm25": h.bm25} for h in keyword_hits if h.chunk_id in hydrated]
        exp_rows = [{**hydrated[h.chunk_id], "bm25": h.bm25} for h in exp_hits if h.chunk_id in hydrated]
        related_rows = sorted(
            ({**hydrated[h.chunk_id], "bm25": h.bm25} for h in related_hits if h.chunk_id in hydrated),
            key=lambda r: (r["bm25"] is None, -(r["bm25"] or 0.0), r["chunk_id"]),
        )
        vector_rows = [{**hydrated[h.chunk_id], "distance": h.distance} for h in vector_hits if h.chunk_id in hydrated]

        kw_set = {t.token for t in kw_tokens}
        graph_rows: list[dict] = []
        # 키워드·벡터 상위 문서의 앞뒤 단계를 셋째 목록으로. 키워드 장애 시 representative 연쇄 503 방지 강등
        if q.strategy == "graph_hybrid" and fusion.graph and not keyword_failed:
            first_stage = fuse(keyword_rows, vector_rows, kw_set, tuning, expansion_rows=exp_rows, related_rows=related_rows)
            seeds = list(dict.fromkeys(c.doc.doc_id for c in first_stage))
            graph_query = (orig_query or exp_only_query) if hierarchical else query
            graph_rows = await _timed(ms, "graph", self._graph(flt, GraphSeed(seeds[: tuning.graph.seed_documents], graph_query, tuning.graph.hops), hydrated))
            if graph_rows is None:
                graph_rows, status = [], replace(status, is_fallback=True)
        chunks = fuse(keyword_rows, vector_rows, kw_set, tuning, graph_rows, expansion_rows=exp_rows, related_rows=related_rows)
        # 모델은 합친 뒤의 차례에만. 그래프의 씨앗과 근거 판정의 코사인은 규칙 그대로
        ordered = ranking.reorder(q.ranker, chunks, degraded=status.is_fallback)
        kw_hit_count = (
            len({r["chunk_id"] for r in (*keyword_rows, *exp_rows, *related_rows)})
            if hierarchical else len(keyword_rows)
        )
        trace = Trace(dict_version, tuple(kw_tokens), kw_hit_count, len(vector_rows), len(graph_rows), ms, sent)
        concepts_out = [MatchedConcept(c.concept_id, c.canonical_term, c.synonyms, c.description) for c in matched]
        top1 = 1 - vector_rows[0]["distance"] if vector_rows else None  # 채우기를 통과한 벡터 1위
        return RetrievalResult(ordered or chunks, concepts_out, trace, status, top1, laws, q.ranker.version if ordered else None)

    async def _by_version(self, flt: AccessFilter) -> AccessFilter:
        """볼 수 있는 현행 판이 적으면 그 번호로 찾는 조건, 많으면 받은 조건 그대로. 열람 조건으로 바로 찾으면 DB 가 낱말마다의 통계(못 보는 문서의 낱말도 듦)로
        색인 차례와 "볼 수 있는 조각마다 점수 매기기" 사이를 오가, 못 보는 낱말 하나로 걸린 시간이 수백 ms 바뀜(실측). 번호로 좁히면 그 일이 없음."""
        ids = await self.store.visible_versions(flt, FEW_VERSIONS + 1)
        return replace(flt, version_ids=tuple(ids)) if len(ids) <= FEW_VERSIONS else flt

    async def _keyword(self, flt: AccessFilter, query: str, related: list[str], k: int) -> tuple[list[KeywordHit] | None, bool]:
        """원본 질의 키워드 검색과, 대표 사규를 못 읽어 덜 찾았는지. 원본이 실패면 None(키워드 채널 실패), 대표 사규만 실패하면 원본 결과 유지."""
        if not query:
            return [], False
        hits = await self._keyword_lane("키워드 검색 실패, 벡터 채널만 씀", self.keyword.search, flt, query, k)
        if hits is None:
            return None, False
        have = {h.doc_id for h in hits}
        missing = [d for d in related if d not in have]
        if missing:  # 대표 사규는 키워드 목록 끝(doc_id 순)에 붙여 후보에 넣기만 함(가산 없음)
            more = await self._keyword_lane("대표 사규 조회 실패, 키워드 결과만 씀", self.keyword.representative, flt, missing, query)
            return hits + (more or []), more is None
        return hits, False

    async def _keyword_lane(self, what: str, call, *args) -> list[KeywordHit] | None:
        """키워드 포트 호출 하나(원본 · 확장 검색, 대표 사규). IndexUnavailable 이면 search.keyword_fallback 로그 후 None."""
        hits = await attempt(call(*args), what, "keyword", event="search.keyword_fallback")
        return None if hits is None else list(hits)

    def _call_embedder(self, text: str, egress: EmbedEgress, cancelled: threading.Event) -> list[float] | None:
        if cancelled.is_set():
            return None
        if self._embedder_accepts_egress:
            return self.embedder.embed_query(text, egress=egress)
        return self.embedder.embed_query(text)

    async def _embed(self, text: str, on_embed: Callable[[str], None] | None = None, *,
                     pack: str | None = None, question_text: str | None = None) -> list[float] | None:
        """질의 임베딩. 못 쓰면(꺼짐·장애·정책 거부·시간 초과) None: 사내·법령 모두 키워드만. 원격에 보낸 것은 `on_embed` 에 알림."""
        if not self.cfg.vector_channel_enabled:
            return None
        if self.server is not None and not self.server.alive:
            metrics.search_fallback("embedding")
            return None
        cancelled = threading.Event()
        egress = EmbedEgress(pack=pack, question_text=question_text, note=on_embed)
        try:
            # ponytail: to_thread 는 기본 실행기를 같이 씀. 시간 초과 뒤에도 이미 보낸 HTTP 요청은 제한까지 남음.
            with metrics.embedding():
                return await asyncio.wait_for(asyncio.to_thread(self._call_embedder, text, egress, cancelled), self.cfg.embed_timeout_s)
        except Exception as e:
            cancelled.set()
            # 예외 글은 남기지 않음(값이 들 수 있음, logs.py). 종류만. 요청마다 남아 traceback 도 뺌
            log.warning("임베딩 실패, 키워드 채널만 씀: %s", type(e).__name__,
                        extra={"event": "search.fallback", "code": type(e).__name__})
            metrics.search_fallback("embedding")
            if self.server is not None and is_unanswered(e):
                self.server.suspect()
            return None
        finally:
            cancelled.set()

    async def _vector(self, vec: asyncio.Future, flt: AccessFilter, k: int) -> list[VectorHit] | None:
        """사내 벡터 채널. 임베딩·벡터 색인을 못 쓰면 None(키워드만). 법령과 같은 임베딩을 기다리므로 shield."""
        v = await asyncio.shield(vec)
        if v is None:
            return None
        return await attempt(self.vector.search(flt, v, k), "벡터 검색 실패, 키워드 채널만 씀", "vector")

    async def _law_vector(self, vec: asyncio.Future, today: date) -> list[LawRow] | None:
        """법령 벡터 채널. 임베딩을 못 쓰면 None(키워드만). 법령 쪽이 취소돼도 사내 쪽 임베딩은 남김(shield)."""
        v = await asyncio.shield(vec)
        return None if v is None else await self.laws.vector(today, v, LAW_TOP_K)

    async def _laws(self, query: str, vec: asyncio.Future, today: date, q: RetrievalQuery) -> list[RelatedLaw]:
        """관련 법령(참고, 경계 계약 4.15). 법령은 열람 제한이 없어 누구에게나 같아야 하므로 열람 조건도 질의 확장(요청자마다 다름)도
        쓰지 않고 이번 질의의 토큰만. 근거 부족 판정·사내 결과에는 들어가지 않음.
        참고 칸이라 법령 색인의 일시 장애(`IndexUnavailable`)만 빈 목록으로 줄이고 사내 결과는 그대로 냄(백엔드 결정)."""
        try:
            keyword_rows, vector_rows = await gather_or_cancel(
                self.laws.keyword(today, query, LAW_TOP_K) if query else asyncio.sleep(0, []),
                self._law_vector(vec, today))
        except IndexUnavailable as e:
            # 예외 글은 남기지 않음(logs.py). 종류만. reason_codes 에는 더하지 않음(명세에 없는 값)
            code = type(e.__cause__ or e).__name__
            log.warning("관련 법령 찾기 실패, 빈 목록으로: %s", code, extra={"event": "search.laws_failed", "code": code})
            metrics.search_fallback("law")
            return []
        return fuse_laws(keyword_rows, vector_rows, q.tuning, q.law_min)

    async def find_laws(self, q: LawQuery) -> tuple[list[LawRow], Status]:
        """조문 찾기(조회 API): `q.on` 에 시행 중인 판의 조각을 순위대로, 바뀌지 않는 번호가 있는 법만. 관련 법령과 같은 채널과 노출 하한(`similarity_min`).
        채널 하나가 죽으면 남은 것으로, 둘 다 죽으면 `IndexUnavailable`(문서 검색과 같음)."""
        async def by_vector() -> list[LawRow] | None:
            vector = await self._embed(q.text, pack=q.pack)
            return None if vector is None else await self.laws.vector(q.on, vector, q.k, numbered=True)
        lost = "법령 채널 하나 실패, 남은 채널만 씀"
        keyword_rows, vector_rows = await gather_or_cancel(
            attempt(self.laws.keyword(q.on, " ".join(tokenize_ko(q.text)), q.k, numbered=True), lost, "law"), attempt(by_vector(), lost, "law"))
        if keyword_rows is None and vector_rows is None:
            raise IndexUnavailable("모든 법령 검색 채널을 사용할 수 없습니다")
        status = Status(keyword_rows is None or vector_rows is None, ("EMBEDDING_UNAVAILABLE",) if vector_rows is None else ())
        return rank_laws(keyword_rows or [], vector_rows, q.rrf_k, q.similarity_min), status

    async def _graph_meta(self, flt: AccessFilter, doc_ids: list[str], hops: int) -> dict[str, dict] | None:
        """문서 ID → 협업 그래프 메타(볼 수 있는 현행 문서만, 그래프가 있는 것만). 관계를 못 읽으면 None(관계가 없는 것과 다름).
        외부 그래프 어댑터가 준 명제도 `assertion_id` 로 PG 원본(`verify_assertions`)에서 직접 검증합니다(P0-3)."""
        if not doc_ids:
            return {}
        docs = await self.store.graph_docs(flt, doc_ids)
        if not docs:
            return {}
        seeds = [d for d in dict.fromkeys(doc_ids) if d in docs]
        found = await attempt(collect_graph_edges(self.graph, self.store, flt, seeds, self.cfg.graph_budget(hops)),
                              "관계 조회 실패, 관계 없이 답함", "graph")
        if found is None:
            return None
        edges, blocked = found
        if not edges:
            return {}
        metas = {
            doc_id: build_graph_meta(
                doc_id, title, edges, max_hops=hops, blocked_intermediates=blocked
            )
            for doc_id, title in docs.items()
        }
        return {d: m for d, m in metas.items() if m}

    async def _graph(self, flt: AccessFilter, seed: GraphSeed, hydrated: dict[str, dict]) -> list[dict] | None:
        """그래프 채널(설계 §4.2 5번): 상위 문서(씨앗) 자신과 그 앞뒤 단계 문서마다 대표 청크. 공용 조건(`flt`)을
        통과한 문서만. 아직 안 채운 대표 청크만 원본 저장소에서 한 번 더 채웁니다. 관계나 대표 청크를 못 읽으면 None."""
        seeds = list(seed.doc_ids)
        metas = await self._graph_meta(flt, seeds, seed.hops) if seeds else {}
        if metas is None:
            return None
        docs = list(dict.fromkeys([*seeds, *(d for s in seeds for d in _step_doc_ids(metas.get(s, {})))]))
        if not docs:
            return []
        hits = await self._keyword_lane("그래프 대표 청크 조회 실패, 그래프 채널 생략",
                                        self.keyword.representative, flt, docs, seed.query)
        if hits is None:
            return None
        missing_ids = list(dict.fromkeys(h.chunk_id for h in hits if h.chunk_id not in hydrated))
        if missing_ids:
            hydrated = {**hydrated, **(await self.store.hydrate_chunks(flt, missing_ids))}
        order = {d: i for i, d in enumerate(docs)}  # 씨앗(키워드·벡터 순) 다음 이웃(씨앗 순, 앞 → 뒤 단계). 이미 넣은 문서는 건너뜀
        rows = [hydrated[h.chunk_id] for h in hits if h.chunk_id in hydrated and hydrated[h.chunk_id]["doc_id"] in order]
        return sorted(rows, key=lambda r: order[r["doc_id"]])

    async def visible_doc_ids(self, doc_ids: list[str], who: Reader, *, today: date,
                              gate: Gate) -> list[str]:
        """고른 문서 중 요청자가 볼 수 있는 현행 문서(활성 팩, 벤치마크 제외). 순서는 받은 대로."""
        return await self._visible(access_filter(who, active_packs(who.ctx, False), today, doc_ids=list(dict.fromkeys(doc_ids)), gate=gate))

    async def watch(self, who: Reader, *, today: date, gate: Gate) -> Callable[[list[str]], Awaitable[list[str]]]:
        """요청 처음에 부름. 돌려준 함수는 `visible_doc_ids` 를 요청 도중에 다시 보되, 요청자의 계정이 그사이 중지됐거나 역할 · 부서가 바뀌었거나 한시로 열린 부서가 닫혔으면 빈 값.
        계정 줄이 처음부터 없으면(비로그인 · 시스템 토큰 · 평가, 계정이 다른 곳에 있음) 문서만 봄."""
        account = await self.store.account(who.ctx.user_id) if who.ctx.user_id else None

        async def still_visible(doc_ids: list[str]) -> list[str]:
            flt = access_filter(who, active_packs(who.ctx, False), today, doc_ids=list(dict.fromkeys(doc_ids)), gate=gate)
            return await self._visible(replace(flt, account=account and replace(account, granted_depts=tuple(who.ctx.granted_depts))))
        return still_visible

    async def _visible(self, flt: AccessFilter) -> list[str]:
        if not flt.doc_ids:  # 비면 조건이 없는 것과 같아 모든 문서가 듦
            return []
        visible = await self.store.visible_docs(flt)
        return [d for d in flt.doc_ids if d in visible]

    async def hidden_doc_ids(self, doc_ids: list[str], who: Reader, *, today: date) -> dict[str, str]:
        """고른 문서 중 현행·활성 팩인데 요청자가 볼 수 없는 문서 → 등급(약속서 00 4.2 "볼 수 없는 문서", 감사 ACL_DENIED 대상,
        등급은 감사 reason). 없는 ID·현행이 아닌 문서·다른 팩 문서는 빠짐. user·ACTIVE 가 아니면 빈 값. 순서는 받은 대로."""
        ids = list(dict.fromkeys(doc_ids))
        if not ids:
            return {}
        found = await self.store.hidden_docs(who, active_packs(who.ctx, False), today, ids)
        return {d: found[d] for d in ids if d in found}

    async def unverified_doc_ids(self, doc_ids: list[str], who: Reader, *, today: date,
                                 cycle: DocumentReviewCycle) -> set[str]:
        """응답에 낼 문서 중 낡은 현행 문서(`unverified` 배지, 경계 계약 4.11). 열람·현행 조건을 한 번 더 걸어 읽음."""
        rows = await self.store.review_rows(who, active_packs(who.ctx, True), doc_ids, today)
        return {r["doc_id"] for r in rows if review_overdue(r, cycle, today)}

    async def discoverable_hints(self, q: str, who: Reader, *, today: date, tuning: SearchTuning) -> list[DiscoverHint]:
        """볼 수 없는 공개 표시 문서 중 제목이 질의와 겹치는 것(설계 §3). user·ACTIVE 가 아니면 빈 목록."""
        packs = active_packs(who.ctx, False)
        if hidden_predicate(who, packs, today) is None:
            return []
        dictionary = ontology.current()
        concepts = usable_concepts(who, dictionary.concepts, packs)
        # 제목 매칭은 스위치와 관계없이 늘 동의어로 넓힘(설계 §3, 6차 11번 연봉 ↔ 급여). `expansion.mode` 의 `off` 는
        # R3 기준값을 확장 없이 잰 찾기(retrieve)를 지키는 것이고, 이 안내는 R3 판정에 쓰이지 않음. 개념 수 상한도 찾기에만 걸고
        # 여기서는 맞은 개념 모두로 넓힘(안내 재현율을 낮출 이유가 없음)
        _, kw, _ = expand(tokenize_ko(q), concepts, dictionary.fingerprint, True, tuning.expansion.tokens, None)
        qset = {t.token for t in kw}
        if not qset:
            return []
        hits = []
        for r in await self.store.discoverable(who, packs, today):
            overlap = len(qset & set(_term_tokens(r["title"], dictionary.fingerprint)))  # 제목 토큰은 제목·사전 지문으로 캐시
            if overlap:
                hits.append((-overlap, r["doc_id"], DiscoverHint(r["doc_id"], r["title"], r["dept_name"], r["dept_owner"])))
        return [h[2] for h in sorted(hits)][: tuning.display.hidden_notices]

    async def procedure_graph(self, query: GraphQuery, who: Reader, *, today: date) -> list[GraphItem] | None:
        """요청 문서(볼 수 있는 현행 문서만)의 앞뒤 `hops` 단계 협업 그래프(설계 §5). 가리키는 문서는 한 번에 조회. 관계를 못 읽으면 None."""
        doc_ids = list(query.doc_ids)
        packs = active_packs(who.ctx, False)
        scope = authorization_scope(who, packs, today, gate=query.gate)
        metas = await self._graph_meta(AccessFilter(scope, SearchCriteria()), doc_ids, query.hops)
        if metas is None:
            return None
        targets = set().union(*map(_referenced_ids, metas.values()), (d for d, meta in metas.items() if meta["conflicts"]))
        docs = await self.store.graph_targets(who, packs, sorted(targets), today, gate=query.gate) if targets else {}
        shown = {d: filter_graph(d, metas[d], docs) for d in doc_ids if metas.get(d)}
        return [GraphItem(d, meta) for d, meta in shown.items() if meta]
