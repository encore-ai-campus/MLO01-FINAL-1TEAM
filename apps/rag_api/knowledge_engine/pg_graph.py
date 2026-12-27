"""`knowledge_assertion` 을 읽는 PG 그래프 어댑터(검색 포트 · 어댑터 구현 계획 3절). `pg_backend.py` 의 나머지 어댑터와 같은 규칙:
열람 조건은 `acl.py` 가 계산한 `AccessFilter` 를 번역만 하고, 값 자리 이름은 SQL 안의 글자와 겹치지 않게 짓습니다."""
from collections.abc import Sequence

from rag_api.knowledge_engine.acl import AccessFilter, predicate, render
from rag_api.knowledge_engine.failures import index_failure
from rag_api.knowledge_engine.ports import Direction, GraphEdge, RelationType
from rag_api.knowledge_engine.types import GraphBudget
from rag_shared.policy.protection_sql import derivable_sql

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


def edge_of(row) -> GraphEdge:
    return GraphEdge(row["relation_type"], row["subject_key"], row["object_key"], row["cond"],
                     row["source_doc_id"], row["evidence_version_id"], row["assertion_id"])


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

    @index_failure("관계 조회 실패")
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
        return [edge_of(r) for r in rows]
