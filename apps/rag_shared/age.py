"""Apache AGE 공통 설정 검증 · `agtype` 파싱 · 기동 준비 확인(`verify_age_ready`).

`rag_api` 와 `rag_pipeline` 이 서로 import 하지 않고(패키지 경계) 공유하는 최소 공용 도우미입니다.
서비스 계정 비-슈퍼유저 전제(`shared_preload_libraries='age'`)를 지키므로 `LOAD 'age'` 를 실행하지 않습니다.
"""
from collections.abc import Iterable
import json
import re
from uuid import UUID

AGE_GRAPH_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
DEFAULT_AGE_GRAPH_NAME = "rag_graph"
GRAPH_BACKENDS = frozenset({"pg", "age"})
RELATION_LABELS: dict[str, str] = {
    "precedes": "PRECEDES",
    "requiresForm": "REQUIRES_FORM",
    "conflictsWith": "CONFLICTS_WITH",
}


def validate_graph_backend(value: str) -> str:
    if value not in GRAPH_BACKENDS:
        raise ValueError(f"GRAPH_BACKEND: 'pg' 또는 'age' 여야 합니다 ({value!r})")
    return value


def validate_age_graph_name(value: str) -> str:
    if not isinstance(value, str) or not AGE_GRAPH_NAME_RE.fullmatch(value):
        raise ValueError(f"AGE_GRAPH_NAME: 소문자·숫자·밑줄 1~63자여야 합니다 ({value!r})")
    return value


def agtype_to_str(value) -> str | None:
    """AGE `agtype` 반환값을 파이썬 문자열(또는 None)로 변환합니다."""
    if value is None:
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw or raw == "null":
            return None
        if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            try:
                parsed = json.loads(raw)
                return str(parsed) if parsed is not None else None
            except json.JSONDecodeError:
                return raw[1:-1]
        return raw
    return str(value)


def agtype_to_uuid(value) -> UUID | None:
    """AGE `agtype` UUID 문자열을 `UUID` 객체로 변환합니다. 빈 값·형식 오류는 None."""
    if isinstance(value, UUID):
        return value
    text = agtype_to_str(value)
    if not text:
        return None
    try:
        return UUID(text)
    except ValueError:
        return None


def merge_edge_cypher_sql(graph_name: str, relation_type: str) -> str:
    """`AgeGraphSync` · `age_maintenance` 공용 `assertion_id` 기준 멱등 Cypher `MERGE` SQL 생성기."""
    name = validate_age_graph_name(graph_name)
    label = RELATION_LABELS[relation_type]
    return (
        f"SELECT * FROM ag_catalog.cypher('{name}', $$ "
        f"MERGE (s:Doc {{doc_id: $subject_key}}) "
        f"MERGE (o:Doc {{doc_id: $object_key}}) "
        f"MERGE (s)-[r:{label} {{assertion_id: $assertion_id}}]->(o) "
        f"SET r.source_doc_id = $source_doc_id, r.evidence_version_id = $evidence_version_id "
        f"$$, $1::agtype) AS (v agtype)"
    )


async def lock_doc_vertices(conn, graph_name: str, doc_ids: Iterable[str]) -> None:
    """서로 다른 문서의 동시 게시가 같은 대상 `Doc` 정점을 `MERGE` 할 때 중복 정점 생성을 막기 위해
    정렬 순서로 트랜잭션 자문 잠금(`pg_advisory_xact_lock`)을 획득합니다(교착 방지)."""
    name = validate_age_graph_name(graph_name)
    for key in sorted({k for k in doc_ids if k}):
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"{name}:Doc:{key}")


async def verify_age_ready(conn, graph_name: str) -> None:
    """`GRAPH_BACKEND=age` 기동 시 AGE 확장·그래프·비-슈퍼유저 실행 권한을 fail-closed 검증합니다.

    1) `pg_extension` 에 `age` 존재
    2) `ag_catalog.ag_graph` 에 `graph_name` 존재
    3) 현재 서비스 계정으로 `SET LOCAL search_path` 후 `ag_catalog.cypher(..., LIMIT 0)` 1회 실행
    """
    name = validate_age_graph_name(graph_name)
    has_ext = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname = 'age')")
    if not has_ext:
        raise RuntimeError("Apache AGE 확장('age')이 설치되어 있지 않습니다")
    has_graph = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM ag_catalog.ag_graph WHERE name = $1)", name)
    if not has_graph:
        raise RuntimeError(f"Apache AGE 그래프 '{name}' 이 존재하지 않습니다")
    async with conn.transaction():
        await conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')
        await conn.fetch(
            f"SELECT * FROM ag_catalog.cypher('{name}', $$ MATCH (n:Doc) RETURN n LIMIT 0 $$) AS (v agtype)"
        )
