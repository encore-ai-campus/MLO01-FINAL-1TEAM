"""쓰기 측 그래프 투영 포트(`GraphSync`)와 PostgreSQL 기본 구현(`PgGraphSync`).

문서 게시·복원·승인 트랜잭션 안에서 규칙 엣지(`rule_edges`)를 `knowledge_assertion` 에 넣고
삽입된 `assertion_id` 를 `SyncedEdge` 로 돌려줍니다.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
import uuid

from rag_shared.policy.protection import withheld
from rag_shared.rule_edges import rule_edges


@dataclass(frozen=True)
class SyncedEdge:
    assertion_id: uuid.UUID
    relation_type: str
    subject_key: str
    object_key: str
    source_doc_id: str
    evidence_version_id: uuid.UUID


class GraphSync(Protocol):
    async def sync_rule_edges(
        self, conn, head: Mapping[str, Any], vid: uuid.UUID, doc: Mapping[str, Any]
    ) -> list[SyncedEdge]: ...


class PgGraphSync:
    """실시간 규칙 엣지(경계 계약 4.9): 새 판 머리말로 만듦. 이전 판의 엣지는 포인터를 옮길 때
    트리거(fn_sync_doc_acl_to_semantics)가 끔. A급은 만들지 않음(fn_block_grade_a_semantic_leak 가 막음).
    shortcut: 충돌 쌍(conflicts.yaml)의 conflictsWith 는 만들지 않음. 충돌 쌍을 DB · 팩으로 받게 되면 더함."""

    async def sync_rule_edges(
        self, conn, head: Mapping[str, Any], vid: uuid.UUID, doc: Mapping[str, Any]
    ) -> list[SyncedEdge]:
        if withheld(doc["security_level"]):
            return []
        edges = rule_edges(head)
        if not edges:
            return []
        # 이름 칸에도 문서 번호: 가리키는 문서가 A급이면 그 제목이 지식 표에 남음(12차 5절 1)
        rows = await conn.fetch(
            "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,"
            " source_doc_id, evidence_version_id, security_level, allowed_depts, source_type, status)"
            " SELECT u.relation_type, u.subject_key, u.subject_key, u.object_key, u.object_key,"
            " $4, $5, $6, $7, 'rule', 'approved'"
            " FROM unnest($1::varchar[], $2::varchar[], $3::varchar[])"
            " AS u(relation_type, subject_key, object_key)"
            " RETURNING assertion_id, relation_type, subject_key, object_key",
            [e.relation_type for e in edges],
            [e.subject_key for e in edges],
            [e.object_key for e in edges],
            head["doc_id"],
            vid,
            doc["security_level"],
            list(doc["allowed_depts"]),
        )
        return [
            SyncedEdge(
                assertion_id=r["assertion_id"],
                relation_type=r["relation_type"],
                subject_key=r["subject_key"],
                object_key=r["object_key"],
                source_doc_id=head["doc_id"],
                evidence_version_id=vid,
            )
            for r in rows
        ]
