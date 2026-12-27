"""Apache AGE 읽기 어댑터(`AgeGraphStore`)와 PG 안전 폴백 래퍼(`FallbackGraphStore`, 계획 2.5절).

- 비-슈퍼유저 전제(`shared_preload_libraries='age'`): 쿼리 경로에서 `LOAD 'age'` 를 실행하지 않고
  `SET LOCAL search_path = ag_catalog, "$user", public` 만 사용합니다.
- 이 모듈은 `document` / `chunk` 테이블을 직접 `FROM`/`JOIN` 하지 않습니다(`tests/security/test_static.py` 통과).
  최종 명제 권위 검증은 엔진의 `DocumentStore.verify_assertions` 가 PG 원본에서 수행합니다.
"""
from collections.abc import Callable, Sequence
import json
import logging

import asyncpg

from rag_api.knowledge_engine.acl import AccessFilter
from rag_api.knowledge_engine.pg_backend import isolated_tx
from rag_api.knowledge_engine.ports import Direction, GraphEdge, GraphStore, IndexUnavailable, RelationType
from rag_api.knowledge_engine.types import GraphBudget
from rag_shared import metrics
from rag_shared.age import (DEFAULT_AGE_GRAPH_NAME, RELATION_LABELS, agtype_to_str, agtype_to_uuid, validate_age_graph_name,
                            verify_age_ready)  # noqa: F401
from rag_shared.errors import DB_UNAVAILABLE

log = logging.getLogger(__name__)


def _step_cypher_sql(graph_name: str, relation_type: RelationType, direction: Direction) -> str:
    label = RELATION_LABELS[relation_type]
    match_var = "s" if direction == "out" else "o"
    return (
        f"SELECT * FROM ag_catalog.cypher('{graph_name}', $$ "
        f"MATCH (s:Doc)-[r:{label}]->(o:Doc) "
        f"WHERE {match_var}.doc_id IN $frontier "
        f"RETURN r.assertion_id, s.doc_id, o.doc_id, r.source_doc_id, r.evidence_version_id "
        f"ORDER BY s.doc_id, o.doc_id, r.assertion_id "
        f"LIMIT $limit "
        f"$$, $1::agtype) AS ("
        f"assertion_id agtype, subject_key agtype, object_key agtype, "
        f"source_doc_id agtype, evidence_version_id agtype)"
    )


class AgeGraphStore:
    """Apache AGE 1-hop 관계별 탐색 어댑터(`GraphStore` Protocol 구현)."""

    def __init__(self, pool, graph_name: str = DEFAULT_AGE_GRAPH_NAME, *,
                 timeout_ms: int = GraphBudget.statement_timeout_ms, store=None):
        self.pool = pool
        self.graph_name = validate_age_graph_name(graph_name)
        self.timeout_ms = timeout_ms
        self.store = store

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
        sql = _step_cypher_sql(self.graph_name, relation_type, direction)
        # store 가 연결된 경우 ACL·필터링 전 LIMIT 잘림(굶주림)을 피하려고 넉넉한 상한으로 후보를 조회한 뒤
        # PG 원본 verify_assertions(flt) 로 검증·결정적 정렬 후 최종 limit 만 반환합니다.
        fetch_limit = int(limit) if self.store is None else min(max(int(limit) * 16, 1024), 4096)
        params = json.dumps({"frontier": nodes, "limit": fetch_limit}, ensure_ascii=False)
        async with self.pool.acquire() as conn, isolated_tx(conn, readonly=True):
            await conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')
            await conn.execute(f"SET LOCAL statement_timeout = {int(self.timeout_ms)}")
            rows = await conn.fetch(sql, params)
        if self.store is not None:
            candidate_ids = [aid for r in rows if (aid := agtype_to_uuid(r["assertion_id"])) is not None]
            if not candidate_ids:
                return []
            verified = await self.store.verify_assertions(flt, candidate_ids)
            node_set = set(nodes)
            filtered = [
                edge
                for edge in verified.values()
                if edge.relation_type == relation_type
                and (edge.subject_key if direction == "out" else edge.object_key) in node_set
            ]
            filtered.sort(key=lambda e: (e.subject_key, e.object_key, str(e.assertion_id or "")))
            return filtered[: int(limit)]
        edges: list[GraphEdge] = []
        for r in rows:
            subject_key = agtype_to_str(r["subject_key"])
            object_key = agtype_to_str(r["object_key"])
            source_doc_id = agtype_to_str(r["source_doc_id"])
            if not (subject_key and object_key and source_doc_id):
                continue
            edges.append(
                GraphEdge(
                    relation_type=relation_type,
                    subject_key=subject_key,
                    object_key=object_key,
                    cond=None,
                    source_doc_id=source_doc_id,
                    evidence_version_id=agtype_to_uuid(r["evidence_version_id"]),
                    assertion_id=agtype_to_uuid(r["assertion_id"]),
                )
            )
        return edges


class FallbackGraphStore:
    """AGE 읽기 실패 시 PG 원본 `GraphStore` 로 안전 폴백(계획 2.5절 · Plan2-P2-4).

    - `DB_UNAVAILABLE`(PG 전체 연결 장애)은 잡지 않고 즉시 재발생(503)합니다.
    - `IndexUnavailable` · AGE 관련 `asyncpg.PostgresError` 만 잡아 폴백하고 구조화 경고 로그(`search.graph_fallback`)를 남깁니다.
    - `primary` 가 `isolated_tx` (독립 트랜잭션 또는 SAVEPOINT)로 실행되므로 앞선 SQL 오류가
      폴백 쿼리에 `InFailedSqlTransactionError` 를 남기지 않습니다.
    """

    def __init__(self, primary: GraphStore, fallback: GraphStore, *, on_fallback: Callable[[Exception], None] | None = None):
        self.primary = primary
        self.fallback = fallback
        self.on_fallback = on_fallback

    async def step_edges(
        self,
        flt: AccessFilter,
        frontier: Sequence[str],
        *,
        relation_type: RelationType,
        direction: Direction,
        limit: int,
    ) -> list[GraphEdge]:
        if relation_type == "conflictsWith":  # 한 단계 조회라 그래프로 얻는 것이 없고, 화면에서 등록한 쌍이 밤을 기다리지 않고 바로 듣게
            return await self.fallback.step_edges(flt, frontier, relation_type=relation_type, direction=direction, limit=limit)
        try:
            return await self.primary.step_edges(
                flt, frontier, relation_type=relation_type, direction=direction, limit=limit
            )
        except DB_UNAVAILABLE:
            raise
        except (IndexUnavailable, asyncpg.PostgresError) as exc:
            code = type(exc.__cause__ or exc).__name__
            log.warning("그래프 어댑터 실패, PG 그래프로 폴백: %s", code,
                        extra={"event": "search.graph_fallback", "code": code})
            metrics.search_fallback("graph")
            if self.on_fallback is not None:
                self.on_fallback(exc)
            return await self.fallback.step_edges(
                flt, frontier, relation_type=relation_type, direction=direction, limit=limit
            )
