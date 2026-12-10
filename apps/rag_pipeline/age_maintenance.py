"""Apache AGE 파생 그래프 재구축(`rebuild`) · 야간 정리(`prune`) 유지보수 CLI(계획 2.5절 · Plan2-P3-2).

실행(`rag_batch` 권한 전제):
    python -m rag_pipeline.age_maintenance rebuild [--dry-run] [--graph-name rag_graph]
    python -m rag_pipeline.age_maintenance prune [--dry-run] [--graph-name rag_graph]

원칙:
- PG 원본 `knowledge_assertion` 행은 절대 삭제하지 않고 AGE 파생 그래프만 멱등 재구축·정리합니다.
- 비-슈퍼유저 전제(`shared_preload_libraries='age'`)로 `LOAD 'age'` 를 실행하지 않습니다.
"""
import argparse
import asyncio
import json
import os
import sys

import asyncpg

from rag_shared.age import (RELATION_LABELS, agtype_to_str, validate_age_graph_name, verify_age_ready)

ACTIVE_ASSERTIONS_SQL = """
SELECT ka.assertion_id, ka.relation_type, ka.subject_key, ka.object_key,
       ka.source_doc_id, ka.evidence_version_id
FROM knowledge_assertion ka
JOIN document d ON d.doc_id = ka.source_doc_id
JOIN document_version v ON v.version_id = d.current_version_id
WHERE ka.status = 'approved'
  AND ka.is_active
  AND d.security_level <> 'A'
  AND v.version_status = 'active'
  AND (ka.evidence_version_id IS NULL OR ka.evidence_version_id = d.current_version_id)
  AND ka.relation_type IN ('precedes', 'requiresForm', 'conflictsWith')
ORDER BY ka.assertion_id
"""


def _list_age_assertion_ids_sql(graph_name: str) -> str:
    return (
        f"SELECT * FROM ag_catalog.cypher('{graph_name}', $$ "
        f"MATCH ()-[r]->() RETURN r.assertion_id "
        f"$$) AS (assertion_id agtype)"
    )


def _delete_by_assertion_ids_sql(graph_name: str) -> str:
    return (
        f"SELECT * FROM ag_catalog.cypher('{graph_name}', $$ "
        f"MATCH ()-[r]->() WHERE r.assertion_id IN $assertion_ids DELETE r "
        f"$$, $1::agtype) AS (v agtype)"
    )


def _merge_assertion_sql(graph_name: str, relation_type: str) -> str:
    label = RELATION_LABELS[relation_type]
    return (
        f"SELECT * FROM ag_catalog.cypher('{graph_name}', $$ "
        f"MERGE (s:Doc {{doc_id: $subject_key}}) "
        f"MERGE (o:Doc {{doc_id: $object_key}}) "
        f"MERGE (s)-[r:{label} {{assertion_id: $assertion_id}}]->(o) "
        f"SET r.source_doc_id = $source_doc_id, r.evidence_version_id = $evidence_version_id "
        f"$$, $1::agtype) AS (v agtype)"
    )


async def _age_assertion_ids(conn, graph_name: str) -> set[str]:
    rows = await conn.fetch(_list_age_assertion_ids_sql(graph_name))
    out: set[str] = set()
    for r in rows:
        aid = agtype_to_str(r["assertion_id"])
        if aid:
            out.add(aid)
    return out


async def prune_age_graph(conn, graph_name: str = "rag_graph", *, dry_run: bool = False) -> dict:
    """PG 원본에서 철회·비활성·A급·비현행이 된 잔여 `assertion_id` 간선만 AGE 에서 물리 삭제합니다.
    PG `knowledge_assertion` 행은 절대 삭제하지 않습니다."""
    name = validate_age_graph_name(graph_name)
    active_rows = await conn.fetch(ACTIVE_ASSERTIONS_SQL)
    active_ids = {str(r["assertion_id"]) for r in active_rows}
    async with conn.transaction():
        await conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')
        age_ids = await _age_assertion_ids(conn, name)
        stale_ids = sorted(age_ids - active_ids)
        if not dry_run and stale_ids:
            params = json.dumps({"assertion_ids": stale_ids}, ensure_ascii=False)
            await conn.execute(_delete_by_assertion_ids_sql(name), params)
    return {
        "mode": "prune",
        "dry_run": dry_run,
        "graph_name": name,
        "active_assertions": len(active_ids),
        "age_edges": len(age_ids),
        "stale_edges": len(stale_ids),
        "pruned": 0 if dry_run else len(stale_ids),
    }


async def rebuild_age_graph(conn, graph_name: str = "rag_graph", *, dry_run: bool = False) -> dict:
    """PG `knowledge_assertion` 의 유효·현행·비A급 명제로 AGE 그래프를 멱등 재구축합니다."""
    name = validate_age_graph_name(graph_name)
    active_rows = await conn.fetch(ACTIVE_ASSERTIONS_SQL)
    active_ids = {str(r["assertion_id"]) for r in active_rows}
    async with conn.transaction():
        await conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')
        age_ids = await _age_assertion_ids(conn, name)
        stale_ids = sorted(age_ids - active_ids)
        if not dry_run:
            if stale_ids:
                params = json.dumps({"assertion_ids": stale_ids}, ensure_ascii=False)
                await conn.execute(_delete_by_assertion_ids_sql(name), params)
            for row in active_rows:
                params = json.dumps(
                    {
                        "subject_key": row["subject_key"],
                        "object_key": row["object_key"],
                        "assertion_id": str(row["assertion_id"]),
                        "source_doc_id": row["source_doc_id"],
                        "evidence_version_id": (
                            str(row["evidence_version_id"]) if row["evidence_version_id"] is not None else None
                        ),
                    },
                    ensure_ascii=False,
                )
                await conn.execute(_merge_assertion_sql(name, row["relation_type"]), params)
    return {
        "mode": "rebuild",
        "dry_run": dry_run,
        "graph_name": name,
        "active_assertions": len(active_rows),
        "stale_edges": len(stale_ids),
        "pruned": 0 if dry_run else len(stale_ids),
        "merged": 0 if dry_run else len(active_rows),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Apache AGE 파생 그래프 유지보수(rebuild · prune)")
    parser.add_argument("action", choices=("rebuild", "prune"), help="실행 작업: rebuild 또는 prune")
    parser.add_argument("--dry-run", action="store_true", help="실제 AGE 쓰기·삭제 없이 대상 건수만 계산")
    parser.add_argument(
        "--graph-name",
        default=os.environ.get("AGE_GRAPH_NAME", "rag_graph"),
        help="대상 AGE 그래프 이름(기본 AGE_GRAPH_NAME 또는 rag_graph)",
    )
    return parser.parse_args(argv)


async def run_cli(args: argparse.Namespace) -> dict:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise ValueError("DATABASE_URL 이 없습니다")
    name = validate_age_graph_name(args.graph_name)
    conn = await asyncpg.connect(dsn, server_settings={"timezone": "Asia/Seoul"})
    try:
        await verify_age_ready(conn, name)
        if args.action == "rebuild":
            return await rebuild_age_graph(conn, name, dry_run=args.dry_run)
        return await prune_age_graph(conn, name, dry_run=args.dry_run)
    finally:
        await conn.close()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    summary = asyncio.run(run_cli(args))
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
