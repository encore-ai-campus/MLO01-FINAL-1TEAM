"""PostgreSQL 검색 어댑터와 원본 저장소(`DocumentStore`)(검색 포트·어댑터 구현 계획 3절·4절 C).

검색 포트 5종(`PgKeywordIndex` · `PgVectorIndex` · `PgLawIndex` · `PgGraphStore` · `PgArchiveSearch`)은
`acl.py` 가 계산한 `AccessFilter` 를 PG 조건(`predicate`)으로 번역만 합니다.
청크 본문 · 문서 메타 · 명제 출처 판의 원본은 PG 이며 `DocumentStore` 가 열람 · 현행 조건을 다시 걸어 읽습니다.
값 자리 이름은 SQL 안의 글자(JSON 키 등)와 겹치지 않게 짓습니다(`render` 는 따옴표 안도 바꿈).
"""
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from uuid import UUID

import asyncpg

from rag_api.contracts.search import ArchiveSearchRequest, ArchiveSearchResponse
from rag_api.knowledge_engine.acl import (AccessFilter, Account, AuthorizationScope, Sql, access_filter, hidden_predicate,
                                          predicate, render, scope_predicate_sql, visible_predicate)
from rag_api.knowledge_engine.engine import KnowledgeEngine, wait_out
from rag_api.knowledge_engine.ports import (Direction, Embedder, GraphEdge, GraphStore, IndexUnavailable, KeywordHit,
                                            LawRow, RelationType, VectorHit)
from rag_api.knowledge_engine.types import GraphBudget
from rag_api.knowledge_engine.term_stats import TermStats
from rag_api.shared.config import Config, DEFAULT_LAW_EF_SEARCH
from rag_shared.current_version import current_predicate
from rag_shared.laws import NUMBERED_SQL
from rag_shared.policy.document_view import Reader
from rag_shared.policy.protection import Gate
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.policy_settings.search_tuning import SearchTuning
from rag_shared.version_header import HEAD_CHARS

# 법령 벡터 채널의 HNSW 후보 폭. 기본 40 은 0.2 대 유사도에서 상위를 놓쳐 노출 하한(0.21)을 넘는 법령이 빠짐(백엔드 결정 2026-12-02,
# 실데이터 표본에서 정확 검색과 같은 법령, 약 15~25ms). 사내 채널은 기본 그대로. PG 어댑터 내부 값(포트 인자 아님).
LAW_EF_SEARCH = DEFAULT_LAW_EF_SEARCH
# 같은 문장을 여섯 번째부터 값을 모르는 채 짠 계획으로 돌리면 키워드 문장과 법령 벡터 문장은 BM25 · HNSW 색인을 순서대로 읽지 않아 수백 ms ~
# 수 초가 됨: 부를 때마다 값으로 계획을 짬. 사내 벡터 · 대표 청크는 두 계획의 시간이 같아(문서 3,971건 실측) 걸지 않음
PLAN_PER_CALL = "plan_cache_mode = 'force_custom_plan'"
_LAW_DB_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError)

# 지난 실측과 같은 모양(계획 3.4 4번). `<@>` 는 BM25 의 음수라 오름차순이 잘 맞는 순서. 후보(chunk_id·doc_id·bm25)만 반환(결정 1)
# 문서는 현행 판 포인터로만 붙임: `d.doc_id = v.doc_id` 까지 걸면 PostgreSQL 이 같은 뜻의 두 조건을 따로 곱해 볼 수 있는 문서를 1건으로
# 어림하고, BM25 색인을 순서대로 읽는 대신 맞는 청크를 모두 꺼내 점수를 매김(수 초). 포인터가 다른 문서의 판을 가리키는 틀어진 줄은 본문을
# 채울 때(`HYDRATE_CHUNKS_SQL`) 걸러짐
KEYWORD_SQL = """
SELECT c.chunk_id, d.doc_id,
       -(tsv_to_text(c.tsv) <@> to_bm25query({q}, 'idx_chunk_bm25')) AS bm25
FROM chunk c JOIN document_version v ON v.version_id = c.version_id
              JOIN document d ON d.current_version_id = v.version_id
WHERE {where}
  AND c.tsv @@ replace(plainto_tsquery('simple', {q})::text, ' & ', ' | ')::tsquery
ORDER BY tsv_to_text(c.tsv) <@> to_bm25query({q}, 'idx_chunk_bm25')
LIMIT {k}
"""

VECTOR_SQL = """
SELECT c.chunk_id, d.doc_id,
       c.embedding <=> {vec}::halfvec AS distance
FROM chunk c JOIN document_version v ON v.version_id = c.version_id
              JOIN document d ON d.doc_id = v.doc_id
WHERE {where}
ORDER BY c.embedding <=> {vec}::halfvec
LIMIT {k}
"""

# 문서마다 대표 청크 하나: 키워드가 가장 잘 맞는 청크, 없으면 첫 청크. 결과는 doc_id 순(DISTINCT ON)
# 토큰이 하나도 맞지 않으면 `<@>` 가 0 이라 bm25 는 NULL(키워드 점수 없음)
REPRESENTATIVE_SQL = """
SELECT DISTINCT ON (d.doc_id)
       c.chunk_id, d.doc_id,
       NULLIF(-(tsv_to_text(c.tsv) <@> to_bm25query({q}, 'idx_chunk_bm25')), 0) AS bm25
FROM chunk c JOIN document_version v ON v.version_id = c.version_id
              JOIN document d ON d.doc_id = v.doc_id
WHERE {where} AND d.doc_id = ANY({doc_ids}::text[])
ORDER BY d.doc_id, tsv_to_text(c.tsv) <@> to_bm25query({q}, 'idx_chunk_bm25'), c.chunk_index
"""

# 빈 질의일 때 문서마다 첫 청크(chunk_index 최소, bm25=NULL, doc_id 순)
REPRESENTATIVE_FIRST_SQL = """
SELECT DISTINCT ON (d.doc_id)
       c.chunk_id, d.doc_id,
       NULL::double precision AS bm25
FROM chunk c JOIN document_version v ON v.version_id = c.version_id
              JOIN document d ON d.doc_id = v.doc_id
WHERE {where} AND d.doc_id = ANY({doc_ids}::text[])
ORDER BY d.doc_id, c.chunk_index
"""

# 원본 채우기(결정 1): 검색 포트가 돌려준 후보 chunk_id 의 본문·토큰·판·문서 메타를 열람·현행 조건({where})을 다시 걸어 읽음
HYDRATE_CHUNKS_SQL = """
SELECT c.chunk_id, c.section_path, c.content, tsvector_to_array(c.tsv) AS lexemes,
       d.doc_id, d.title, v.version_id, v.doc_version, d.doc_type, d.source_tier, d.dept_owner, d.security_level, v.effective_from
FROM chunk c JOIN document_version v ON v.version_id = c.version_id
              JOIN document d ON d.doc_id = v.doc_id
WHERE {where} AND c.chunk_id = ANY({chunk_ids}::text[])
"""

# 명제 원본 직접 검증(P0-3 · 계획 2.2절): 외부 그래프 어댑터가 반환한 assertion_id 를 PG 원본 knowledge_assertion 에서 재확인.
# DB 트리거(20261202_01_rag_v22.sql:249)는 포인터 전환 시 evidence_version_id IS NOT NULL 인 규칙 엣지만 자동 비활성화하고
# NULL 인 수동/충돌 명제는 보존하므로, 승인된 수동 명제 예외로 evidence_version_id IS NULL 을 허용합니다.
VERIFY_ASSERTIONS_SQL = """
SELECT ka.assertion_id, ka.relation_type, ka.subject_key, ka.object_key,
       ka.condition_json::text AS cond, ka.source_doc_id, ka.evidence_version_id
FROM knowledge_assertion ka
JOIN document d ON d.doc_id = ka.source_doc_id
JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where}
  AND ka.assertion_id = ANY({assertion_ids}::uuid[])
  AND ka.status = 'approved'
  AND ka.is_active
  AND {derivable}
  AND (ka.evidence_version_id IS NULL OR ka.evidence_version_id = d.current_version_id)
"""

# 경로 단위 ACL(P0-1 · 계획 2.1절): 중간 정점의 현행 + AuthorizationScope 열람 권한 판정 전용
VISIBLE_GRAPH_NODES_SQL = """
SELECT d.doc_id
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND d.doc_id = ANY({node_ids}::text[])
"""

# 관련 법령(참고, 경계 계약 4.15): 공개 자료라 채운 행 그대로. 열람 조건 없음, `{where}` 는 law_current
LAW_KEYWORD_SQL = """
SELECT lc.law_chunk_id AS chunk_id, lc.doc_code, lr.title, lr.law_version, lc.section_path, lc.content, lr.effective_from,
       -(tsv_to_text(lc.tsv) <@> to_bm25query({q}, 'idx_law_chunk_bm25')) AS bm25
FROM law_chunk lc JOIN law_reference lr ON lr.law_version_id = lc.law_version_id
WHERE {where}
  AND lc.tsv @@ replace(plainto_tsquery('simple', {q})::text, ' & ', ' | ')::tsquery
ORDER BY tsv_to_text(lc.tsv) <@> to_bm25query({q}, 'idx_law_chunk_bm25')
LIMIT {k}
"""

LAW_VECTOR_SQL = """
SELECT lc.law_chunk_id AS chunk_id, lc.doc_code, lr.title, lr.law_version, lc.section_path, lc.content, lr.effective_from,
       lc.embedding <=> {vec}::halfvec AS distance
FROM law_chunk lc JOIN law_reference lr ON lr.law_version_id = lc.law_version_id
WHERE {where}
ORDER BY lc.embedding <=> {vec}::halfvec
LIMIT {k}
"""


def law_current(today: date) -> Sql:
    """시행 중인 법령 판(경계 계약 4.15 판 고르기): active 이고 시행일 ≤ 오늘, 종료일이 없거나 오늘 이후."""
    return Sql("lr.status = 'active' AND lr.effective_from <= $? AND (lr.effective_to IS NULL OR lr.effective_to >= $?)",
               (today, today))


def _law_where(today: date, numbered: bool) -> Sql:
    """`numbered` 면 바뀌지 않는 번호가 있는 줄만(처음 배포한 팩의 옛 줄은 번호를 알 수 없음)."""
    where = law_current(today)
    return Sql(f"{where.text} AND lr.doc_code ~ $?", (*where.args, NUMBERED_SQL)) if numbered else where


# 응답에 낼 현행 문서의 점검 기준(`unverified` 배지, 경계 계약 4.11): 확인 시각·현행 판의 접수·게시 시각·머리말(장). `{where}` 는 acl_predicate
VERIFY_SQL = """
SELECT d.doc_id, d.doc_type, d.last_verified_at, v.source_intake_id, v.created_at, left(v.raw_markdown, {head}) AS head
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND d.doc_id = ANY({doc_ids}::text[])
"""

# 존재 공개 안내: 볼 수 없는 공개 표시 문서의 ID·제목·소관 부서명만. 본문·청크는 읽지 않음
DISCOVERABLE_SQL = """
SELECT d.doc_id, d.title, d.dept_owner, dep.default_name AS dept_name
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
                 JOIN department dep ON dep.dept_code = d.dept_owner
WHERE {hidden} AND d.is_discoverable
"""

# 팩·열람과 관계없이 현행 청크 전체(BM25 통계와 같음). 응답에 내지 않고 판정에만 씀.
# 한 문장이라 N 과 df 가 같은 스냅샷. 단어가 하나도 없어도 N 을 받도록 청크 수 쪽에 LEFT JOIN
# 현행 조건은 shared.current_version.current_predicate 와 같음(종료일이 오늘 이전이면 뺌). `ts_stat` 안쪽 질의는 문자열이라
# 값 자리를 못 써서 `{today}` 에 `date` 객체로 만든 글자(YYYY-MM-DD)를 넣음(사용자 입력 아님)
TERM_STATS_SQL = """
SELECT n.total, s.word, s.ndoc
FROM (SELECT count(*) AS total
      FROM chunk c JOIN document d ON d.current_version_id = c.version_id
                    JOIN document_version v ON v.version_id = c.version_id
      WHERE v.version_status = 'active' AND (v.effective_to IS NULL OR v.effective_to >= '{today}'::date)) n
LEFT JOIN ts_stat($$
      SELECT c.tsv FROM chunk c JOIN document d ON d.current_version_id = c.version_id
                                 JOIN document_version v ON v.version_id = c.version_id
      WHERE v.version_status = 'active' AND (v.effective_to IS NULL OR v.effective_to >= '{today}'::date)$$) s ON TRUE
"""

# 고른 문서 중 볼 수 있는 현행 문서(qa 5-13). `{where}` 에 doc_id 조건까지 들어 있음
ACCOUNT_SQL = "SELECT user_id, role, dept_code, extra_depts FROM user_account WHERE user_id = {user_id}"
VISIBLE_DOCS_SQL = """
SELECT d.doc_id, d.security_level
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where}
"""

# 조건에 드는 현행 판의 번호(문서 찾기가 먼저 읽음). `{where}` 는 후보 찾기와 같은 조건
VISIBLE_VERSIONS_SQL = """
SELECT v.version_id
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where}
LIMIT {limit}
"""

# 그래프 1-hop 관계별 탐색(경계 계약 4.9 · 계획 2.3절): 출처 문서 현행·열람 + 승인·활성 + 비A급 + 근거 판 일치(또는 수동 NULL).
# direction='out' 은 subject_key(idx_knowledge_assertion_walk 활용), direction='in' 은 object_key 기준 결정적 정렬 + LIMIT
GRAPH_STEP_OUT_SQL = """
SELECT ka.assertion_id, ka.relation_type, ka.subject_key, ka.object_key,
       ka.condition_json::text AS cond, ka.source_doc_id, ka.evidence_version_id
FROM knowledge_assertion ka
JOIN document d ON d.doc_id = ka.source_doc_id
JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND ka.status = 'approved' AND ka.is_active
  AND {derivable}
  AND ka.relation_type = {relation_type}
  AND ka.subject_key = ANY({frontier}::text[])
  AND (ka.evidence_version_id IS NULL OR ka.evidence_version_id = d.current_version_id)
ORDER BY ka.subject_key, ka.object_key, ka.assertion_id
LIMIT {limit}
"""

GRAPH_STEP_IN_SQL = """
SELECT ka.assertion_id, ka.relation_type, ka.subject_key, ka.object_key,
       ka.condition_json::text AS cond, ka.source_doc_id, ka.evidence_version_id
FROM knowledge_assertion ka
JOIN document d ON d.doc_id = ka.source_doc_id
JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND ka.status = 'approved' AND ka.is_active
  AND {derivable}
  AND ka.relation_type = {relation_type}
  AND ka.object_key = ANY({frontier}::text[])
  AND (ka.evidence_version_id IS NULL OR ka.evidence_version_id = d.current_version_id)
ORDER BY ka.subject_key, ka.object_key, ka.assertion_id
LIMIT {limit}
"""

GRAPH_DOCS_SQL = """
SELECT d.doc_id, d.title
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND d.doc_id = ANY({doc_ids}::text[])
"""

# 그래프가 가리키는 문서. `{where}` 는 visible_predicate(현행 조건 없음): 볼 수 있는 폐기 문서도 남기고 is_active 를 다시 채움.
# 한 번도 게시되지 않은 초안 · 반려 문서는 등급과 상관없이 뺌(서비스 기획서 v2.0 42줄).
# `{current}` 는 현행 판 조건(종료일 지난 대상은 폐기로 보임. 포인터가 없으면 LEFT JOIN 의 NULL 이라 거짓)
GRAPH_TARGETS_SQL = """
SELECT d.doc_id, coalesce({current}, false) AS is_active, d.dept_owner, d.title
FROM document d LEFT JOIN document_version v ON v.version_id = d.current_version_id
WHERE {where} AND d.doc_id = ANY({target_ids}::text[])
  AND EXISTS (SELECT 1 FROM document_version p WHERE p.doc_id = d.doc_id AND p.version_status IN ('active', 'archived'))
"""


async def _fetch(pool, template: str, **params) -> list:
    sql, args = render(template, **params)
    return await pool.fetch(sql, *args)


async def _fetch_with(pool, settings: Sequence[str], template: str, **params) -> list:
    """DB 설정(`이름 = 값`)을 이 트랜잭션에만 걸고 읽음. SET 은 값 자리를 못 받으므로 글에는 코드의 값과 정수만 넣음."""
    sql, args = render(template, **params)
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        await conn.execute("; ".join(f"SET LOCAL {setting}" for setting in settings))
        return await conn.fetch(sql, *args)


async def _vector_fetch(pool, template: str, where: Sql, vec: list[float], k: int, *, settings: Sequence[str] = ()) -> list:
    return await _fetch_with(pool, ("hnsw.iterative_scan = 'relaxed_order'", *settings), template, where=where, vec=str(vec), k=k)


class PgKeywordIndex:
    """BM25(pg_bm25) + tsvector 기반 PG 키워드 색인 어댑터."""

    def __init__(self, pool):
        self.pool = pool

    async def search(self, flt: AccessFilter, query: str, k: int) -> list[KeywordHit]:
        if not query.strip() or k <= 0:
            return []
        # 같은 BM25 는 물리 순서로 나와 다시 적재하면 바뀜 → chunk_id 로 고정(SQL 에 둘째 키를 두면 BM25 인덱스 정렬을 못 탈 수 있음)
        # ponytail: LIMIT k 경계에 걸친 동점 중 무엇이 들어오는지는 여전히 물리 순서. 경계까지 고정하려면 k+여유로 받아 앱에서 자름
        rows = await _fetch_with(self.pool, (PLAN_PER_CALL,), KEYWORD_SQL, where=predicate(flt), q=query, k=k)
        rows = sorted(rows, key=lambda r: (-r["bm25"], r["chunk_id"]))
        return [KeywordHit(r["chunk_id"], r["doc_id"], r["bm25"]) for r in rows]

    async def representative(self, flt: AccessFilter, doc_ids: Sequence[str], query: str) -> list[KeywordHit]:
        ids = list(dict.fromkeys(doc_ids))
        if not ids:
            return []
        if not query.strip():
            rows = await _fetch(self.pool, REPRESENTATIVE_FIRST_SQL, where=predicate(flt), doc_ids=ids)
        else:
            rows = await _fetch(self.pool, REPRESENTATIVE_SQL, where=predicate(flt), q=query, doc_ids=ids)
        return [KeywordHit(r["chunk_id"], r["doc_id"], r["bm25"]) for r in rows]

    async def term_stats(self, today: date) -> TermStats:
        rows = await self.pool.fetch(TERM_STATS_SQL.replace("{today}", today.isoformat()))
        return TermStats(rows[0]["total"], {r["word"]: r["ndoc"] for r in rows if r["word"] is not None})


class PgVectorIndex:
    """pgvector halfvec HNSW 기반 PG 벡터 색인 어댑터."""

    def __init__(self, pool):
        self.pool = pool

    async def search(self, flt: AccessFilter, vector: list[float], k: int) -> list[VectorHit]:
        if k <= 0:
            return []
        # 번호로 찾을 때는 뜻 색인을 끔: 색인을 가까운 차례로 읽다 훑는 상한에 먼저 닿으면 볼 수 있는 조각이 남았는데도 후보가 모자람. 판이 적어 모두 셈해도 짧음
        rows = await _vector_fetch(self.pool, VECTOR_SQL, predicate(flt), vector, k, settings=() if flt.version_ids is None else ("enable_indexscan = off",))
        # relaxed_order 는 순서가 조금 어긋날 수 있음. 동점은 chunk_id(LIMIT 경계 동점은 키워드와 같은 한계)
        rows = sorted(rows, key=lambda r: (r["distance"], r["chunk_id"]))
        return [VectorHit(r["chunk_id"], r["doc_id"], r["distance"]) for r in rows]


class PgLawIndex:
    """관련 법령(공개 자료)의 PG 키워드·벡터 색인 어댑터. DB·연결 오류만 `IndexUnavailable` 로 감싸 올립니다. `today` 는 기준일."""

    def __init__(self, pool, *, ef_search: int = LAW_EF_SEARCH):
        self.pool = pool
        self.ef_search = ef_search

    async def keyword(self, today: date, query: str, k: int, *, numbered: bool = False) -> list[LawRow]:
        if not query.strip() or k <= 0:
            return []
        try:
            rows = await _fetch_with(self.pool, (PLAN_PER_CALL,), LAW_KEYWORD_SQL, where=_law_where(today, numbered), q=query, k=k)
        except _LAW_DB_ERRORS as exc:
            raise IndexUnavailable("법령 키워드 색인 조회 실패") from exc
        rows = sorted(rows, key=lambda r: (-r["bm25"], r["chunk_id"]))
        return [
            LawRow(r["chunk_id"], r["doc_code"], r["title"], r["law_version"], r["section_path"],
                   r["content"], r["effective_from"], bm25=r["bm25"])
            for r in rows
        ]

    async def vector(self, today: date, vector: list[float], k: int, *, numbered: bool = False) -> list[LawRow]:
        if k <= 0:
            return []
        try:
            rows = await _vector_fetch(self.pool, LAW_VECTOR_SQL, _law_where(today, numbered), vector, k,
                                       settings=(PLAN_PER_CALL, f"hnsw.ef_search = {int(self.ef_search)}"))
        except _LAW_DB_ERRORS as exc:
            raise IndexUnavailable("법령 벡터 색인 조회 실패") from exc
        rows = sorted(rows, key=lambda r: (r["distance"], r["chunk_id"]))
        return [
            LawRow(r["chunk_id"], r["doc_code"], r["title"], r["law_version"], r["section_path"],
                   r["content"], r["effective_from"], distance=r["distance"])
            for r in rows
        ]


def isolated_tx(conn, *, readonly: bool = True):
    """공유 커넥션이 이미 트랜잭션 안이면 SAVEPOINT 로, 아니면 독립 읽기 전용 트랜잭션으로 감쌉니다."""
    in_tx = getattr(conn, "is_in_transaction", None)
    if callable(in_tx) and in_tx():
        return conn.transaction()
    return conn.transaction(readonly=readonly)


class PgGraphStore:
    """`knowledge_assertion` 기반 PG 그래프 어댑터(1-hop 관계별 탐색 + statement_timeout)."""

    def __init__(self, pool, *, timeout_ms: int = GraphBudget.statement_timeout_ms):
        self.pool = pool
        self.timeout_ms = timeout_ms

    async def step_edges(
        self,
        flt: AccessFilter,
        frontier: Sequence[str],
        *,
        relation_type: RelationType,
        direction: Direction,
        limit: int,
    ) -> list[GraphEdge]:
        nodes = list(dict.fromkeys(frontier))
        if not nodes or limit <= 0:
            return []
        template = GRAPH_STEP_OUT_SQL if direction == "out" else GRAPH_STEP_IN_SQL
        sql, args = render(template, where=predicate(flt), derivable=derivable_sql(), relation_type=relation_type, frontier=nodes,
                           limit=int(limit))
        async with self.pool.acquire() as conn, isolated_tx(conn, readonly=True):
            await conn.execute(f"SET LOCAL statement_timeout = {int(self.timeout_ms)}")
            rows = await conn.fetch(sql, *args)
        return [
            GraphEdge(r["relation_type"], r["subject_key"], r["object_key"], r["cond"],
                      r["source_doc_id"], r["evidence_version_id"], r["assertion_id"])
            for r in rows
        ]


class PgArchiveSearch:
    """이전 자료 검색의 PG 어댑터(계획 3.1절 · 결정 2 (가)). `search/archive.py` 를 그대로 감쌉니다.
    문서 찾기와 같은 까닭으로 `tuning.min_ms` 는 걸립니다(`wait_out`, 실패는 기다리지 않음). `waits` 는 `KnowledgeEngine` 의 것."""

    def __init__(self, pool, *, waits: bool = True):
        self.pool, self.waits = pool, waits

    async def search(self, body: ArchiveSearchRequest, who: Reader, trace_id: str,
                     *, tuning: SearchTuning, today: date | None = None) -> ArchiveSearchResponse:
        from rag_api.search import archive

        started = time.monotonic()
        found = await archive.search(self.pool, body, who, trace_id, tuning.display.snippet_chars, today=today)
        if self.waits:
            await wait_out(started, tuning.min_ms)
        return found


class DocumentStore:
    """PG 원본 저장소(계획 3.2절, 포트 아님). 검색 후보 채우기·명제 출처 재확인·문서 메타 조회를 맡습니다."""

    def __init__(self, pool):
        self.pool = pool

    async def hydrate_chunks(self, flt: AccessFilter, chunk_ids: Sequence[str]) -> dict[str, dict]:
        ids = list(dict.fromkeys(chunk_ids))
        if not ids:
            return {}
        rows = await _fetch(self.pool, HYDRATE_CHUNKS_SQL, where=predicate(flt), chunk_ids=ids)
        return {r["chunk_id"]: dict(r) for r in rows}

    async def verify_assertions(self, flt: AccessFilter, assertion_ids: Sequence[UUID]) -> dict[UUID, GraphEdge]:
        """외부 그래프 어댑터가 돌려준 `assertion_id` 목록을 PG 원본 `knowledge_assertion` 에서 직접 검증합니다(P0-3)."""
        ids = list(dict.fromkeys(a for a in assertion_ids if a is not None))
        if not ids:
            return {}
        rows = await _fetch(self.pool, VERIFY_ASSERTIONS_SQL, where=predicate(flt), derivable=derivable_sql(), assertion_ids=ids)
        return {
            r["assertion_id"]: GraphEdge(
                r["relation_type"], r["subject_key"], r["object_key"], r["cond"],
                r["source_doc_id"], r["evidence_version_id"], r["assertion_id"],
            )
            for r in rows
        }

    async def visible_graph_nodes(self, scope: AuthorizationScope, node_ids: Sequence[str]) -> set[str]:
        """경로 단위 ACL(P0-1): `AuthorizationScope` 만으로 현행 + 열람 권한 통과 정점 집합을 반환합니다."""
        ids = list(dict.fromkeys(node_ids))
        if not ids:
            return set()
        rows = await _fetch(self.pool, VISIBLE_GRAPH_NODES_SQL, where=scope_predicate_sql(scope), node_ids=ids)
        return {r["doc_id"] for r in rows}

    async def graph_docs(self, flt: AccessFilter, doc_ids: Sequence[str]) -> dict[str, str]:
        ids = list(dict.fromkeys(doc_ids))
        if not ids:
            return {}
        rows = await _fetch(self.pool, GRAPH_DOCS_SQL, where=predicate(flt), doc_ids=ids)
        return {r["doc_id"]: r["title"] for r in rows}

    async def graph_targets(self, who: Reader, packs: list[str], target_ids: Sequence[str], today: date, *,
                            gate: Gate
                            ) -> tuple[dict[str, bool], dict[str, str], dict[str, str]]:
        """볼 수 있는 문서만: (문서 ID → 현행 포인터가 active 버전을 가리키는지, 문서 ID → 소관 부서, 문서 ID → 제목)."""
        ids = list(dict.fromkeys(target_ids))
        if not ids:
            return {}, {}, {}
        rows = await _fetch(self.pool, GRAPH_TARGETS_SQL, current=current_predicate(today),
                            where=visible_predicate(who, packs, gate=gate), target_ids=ids)
        return ({r["doc_id"]: r["is_active"] for r in rows}, {r["doc_id"]: r["dept_owner"] for r in rows},
                {r["doc_id"]: r["title"] for r in rows})

    async def visible_docs(self, flt: AccessFilter) -> dict[str, str]:
        """조건에 드는 현행 문서 ID → 등급(거부 감사의 reason 등에 씀)."""
        return {r["doc_id"]: r["security_level"] for r in await _fetch(self.pool, VISIBLE_DOCS_SQL, where=predicate(flt))}

    async def account(self, user_id: UUID) -> Account | None:
        rows = await _fetch(self.pool, ACCOUNT_SQL, user_id=user_id)
        return Account(**rows[0]) if rows else None

    async def visible_versions(self, flt: AccessFilter, limit: int) -> list[UUID]:
        """조건에 드는 현행 판의 번호(많아도 `limit` 건)."""
        return [r["version_id"] for r in await _fetch(self.pool, VISIBLE_VERSIONS_SQL, where=predicate(flt), limit=limit)]

    async def hidden_docs(self, who: Reader, packs: list[str], today: date, doc_ids: Sequence[str]) -> dict[str, str]:
        """고른 문서 중 현행·활성 팩인데 요청자가 볼 수 없는 문서 → 등급(user·ACTIVE 만)."""
        hidden = hidden_predicate(who, packs, today)
        ids = list(dict.fromkeys(doc_ids))
        if hidden is None or not ids:
            return {}
        where = hidden + Sql(" AND d.doc_id = ANY($?::text[])", (ids,))
        return {r["doc_id"]: r["security_level"] for r in await _fetch(self.pool, VISIBLE_DOCS_SQL, where=where)}

    async def discoverable(self, who: Reader, packs: list[str], today: date) -> list[dict]:
        """존재 공개 안내 후보(user·ACTIVE 만)."""
        hidden = hidden_predicate(who, packs, today)
        if hidden is None:
            return []
        return [dict(r) for r in await _fetch(self.pool, DISCOVERABLE_SQL, hidden=hidden)]

    async def review_rows(self, who: Reader, packs: list[str], doc_ids: Sequence[str], today: date) -> list:
        """고른 문서 중 볼 수 있는 현행 문서의 점검 기준(`review_due_on` 이 받는 행)."""
        ids = list(dict.fromkeys(doc_ids))
        if not ids:
            return []
        return await _fetch(self.pool, VERIFY_SQL, where=predicate(access_filter(who, packs, today, gate=Gate.READ)), doc_ids=ids, head=HEAD_CHARS)


@dataclass(frozen=True)
class PgSearchBundle:
    """PG 검색 어댑터·원본 저장소·엔진 조립 결과."""
    keyword: PgKeywordIndex
    vector: PgVectorIndex
    laws: PgLawIndex
    graph: GraphStore
    store: DocumentStore
    archive: PgArchiveSearch
    engine: KnowledgeEngine


def build_pg_search(pool, embedder: Embedder, cfg: Config, *, waits: bool = True) -> PgSearchBundle:
    """PG 검색 어댑터 5종·원본 저장소·KnowledgeEngine 을 한 번에 조립합니다. `waits` 는 `KnowledgeEngine` 의 것."""
    keyword = PgKeywordIndex(pool)
    vector = PgVectorIndex(pool)
    laws = PgLawIndex(pool, ef_search=cfg.law_ef_search)
    graph = PgGraphStore(pool, timeout_ms=cfg.graph_timeout_ms)
    store = DocumentStore(pool)
    archive_search = PgArchiveSearch(pool, waits=waits)
    engine = KnowledgeEngine(keyword, vector, laws, graph, store, embedder, cfg, waits=waits)
    return PgSearchBundle(keyword, vector, laws, graph, store, archive_search, engine)


def build_search(pool, embedder: Embedder, cfg: Config, *, waits: bool = True) -> PgSearchBundle:
    """설정(`GRAPH_BACKEND`)에 따라 PG 또는 AGE+PG 폴백 그래프 어댑터로 검색 번들을 조립합니다(계획 2.5절)."""
    if cfg.graph_backend == "pg":
        return build_pg_search(pool, embedder, cfg, waits=waits)
    from rag_api.knowledge_engine.age_backend import AgeGraphStore, FallbackGraphStore

    pg = build_pg_search(pool, embedder, cfg)  # PG 조립을 다시 짜지 않음: 그래프와 엔진만 바꿔 끼움
    age_graph = AgeGraphStore(pool, cfg.age_graph_name, timeout_ms=cfg.graph_timeout_ms, store=pg.store)
    graph: GraphStore = FallbackGraphStore(age_graph, pg.graph)
    engine = KnowledgeEngine(pg.keyword, pg.vector, pg.laws, graph, pg.store, embedder, cfg, waits=waits)
    return replace(pg, graph=graph, engine=engine)
