"""Apache AGE 쓰기 투영 어댑터(`AgeGraphSync`, 계획 2.5절 · Plan2-P1-4).

- `rag_pipeline` 전용: `rag_api` 는 절대 이 모듈을 import 하지 않습니다(`test_package_boundary.py` 강제).
- 문서 게시·복원·승인과 같은 PG 단일 트랜잭션(`conn`) 안에서 `PgGraphSync` 실행 직후:
  1) `synced == []` 여부와 무관하게 정리(A급 → `source_doc_id` 전체 삭제, B/C/D → `evidence_version_id IS NOT NULL AND <> vid` 삭제)를 먼저 수행
  2) `synced` 가 있을 때만 `assertion_id` 기준 멱등 `MERGE` 투영
  3) 실패 시 예외를 그대로 올려 같은 PG 트랜잭션 전체 롤백
"""
from collections.abc import Mapping
import json
from typing import Any
import uuid

from rag_pipeline.graph_sync import PgGraphSync, SyncedEdge
from rag_shared.age import RELATION_LABELS, validate_age_graph_name


def _delete_all_for_source_sql(graph_name: str) -> str:
    return (
        f"SELECT * FROM ag_catalog.cypher('{graph_name}', $$ "
        f"MATCH ()-[r]->() WHERE r.source_doc_id = $doc_id DELETE r "
        f"$$, $1::agtype) AS (v agtype)"
    )


def _delete_stale_rules_sql(graph_name: str) -> str:
    # evidence_version_id IS NULL 인 수동/충돌 명제는 DB 트리거(20261202_01_rag_v22.sql:249)와 동일하게 보존합니다.
    return (
        f"SELECT * FROM ag_catalog.cypher('{graph_name}', $$ "
        f"MATCH ()-[r]->() "
        f"WHERE r.source_doc_id = $doc_id "
        f"  AND r.evidence_version_id IS NOT NULL "
        f"  AND r.evidence_version_id <> $vid "
        f"DELETE r "
        f"$$, $1::agtype) AS (v agtype)"
    )


def _merge_edge_sql(graph_name: str, relation_type: str) -> str:
    label = RELATION_LABELS[relation_type]
    return (
        f"SELECT * FROM ag_catalog.cypher('{graph_name}', $$ "
        f"MERGE (s:Doc {{doc_id: $subject_key}}) "
        f"MERGE (o:Doc {{doc_id: $object_key}}) "
        f"MERGE (s)-[r:{label} {{assertion_id: $assertion_id}}]->(o) "
        f"SET r.source_doc_id = $source_doc_id, r.evidence_version_id = $evidence_version_id "
        f"$$, $1::agtype) AS (v agtype)"
    )


class AgeGraphSync:
    """PG `knowledge_assertion` 과 같은 트랜잭션에서 AGE 파생 그래프를 동기 투영합니다."""

    def __init__(self, pg_sync: PgGraphSync, graph_name: str = "rag_graph"):
        self.pg_sync = pg_sync
        self.graph_name = validate_age_graph_name(graph_name)

    async def sync_rule_edges(
        self, conn, head: Mapping[str, Any], vid: uuid.UUID, doc: Mapping[str, Any]
    ) -> list[SyncedEdge]:
        synced = await self.pg_sync.sync_rule_edges(conn, head, vid, doc)
        await conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')
        doc_id = head["doc_id"]
        if doc["security_level"] == "A":
            params = json.dumps({"doc_id": doc_id}, ensure_ascii=False)
            await conn.execute(_delete_all_for_source_sql(self.graph_name), params)
            return []
        prune_params = json.dumps({"doc_id": doc_id, "vid": str(vid)}, ensure_ascii=False)
        await conn.execute(_delete_stale_rules_sql(self.graph_name), prune_params)
        for edge in synced:
            merge_params = json.dumps(
                {
                    "subject_key": edge.subject_key,
                    "object_key": edge.object_key,
                    "assertion_id": str(edge.assertion_id),
                    "source_doc_id": edge.source_doc_id,
                    "evidence_version_id": str(edge.evidence_version_id),
                },
                ensure_ascii=False,
            )
            await conn.execute(_merge_edge_sql(self.graph_name, edge.relation_type), merge_params)
        return synced
