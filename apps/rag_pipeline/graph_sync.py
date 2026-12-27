"""쓰기 측 그래프 투영 포트(`GraphSync`)와 PostgreSQL 기본 구현(`PgGraphSync`).

문서 게시·복원·승인 트랜잭션 안에서, 현행 포인터를 새 판으로 옮긴 뒤에 부릅니다. 규칙 엣지(`rule_edges`)를 `knowledge_assertion` 에 넣고
켜진 채로 들어간 것의 `assertion_id` 를 `SyncedEdge` 로 돌려줍니다. 등록된 충돌 쌍은 만들지 않고 "다시 확인" 할 일만 엽니다.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
import uuid

from rag_shared.knowledge_tasks import open_rechecks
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


INSERT_SQL = """
INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,
                                 source_doc_id, evidence_version_id, security_level, allowed_depts, source_type, status, is_active, approved_by, approved_at)
SELECT u.relation_type, u.subject_key, u.subject_key, u.object_key, u.object_key, $4, $5, $6, $7, 'rule',
       CASE WHEN revoked.approved_by IS NULL THEN 'approved' ELSE 'revoked' END, revoked.approved_by IS NULL, revoked.approved_by, revoked.approved_at
FROM unnest($1::varchar[], $2::varchar[], $3::varchar[]) AS u(relation_type, subject_key, object_key)
LEFT JOIN LATERAL (
    SELECT last.approved_by, last.approved_at
    FROM (SELECT status, approved_by, approved_at FROM knowledge_assertion k
          WHERE k.source_doc_id = $4 AND k.source_type = 'rule' AND k.relation_type = u.relation_type
            AND k.subject_key = u.subject_key AND k.object_key = u.object_key
          ORDER BY k.created_at DESC, k.assertion_id DESC LIMIT 1) last
    WHERE last.status = 'revoked') revoked ON true
RETURNING assertion_id, relation_type, subject_key, object_key, is_active
"""


class PgGraphSync:
    """실시간 규칙 엣지(경계 계약 4.9): 새 판 머리말로 만듦. 이전 판의 엣지는 포인터를 옮길 때
    트리거(fn_sync_doc_acl_to_semantics)가 끔. A급은 만들지 않음(fn_block_grade_a_semantic_leak 가 막음).
    사람이 거둔 관계(`revoked` 이고 거둔 사람이 있음)는 새 판에서도 거둔 채로, 거둔 사람과 때를 함께 옮겨 넣음. 팩 설치가 끈 것은 사람이 없어 해당하지 않음."""

    async def sync_rule_edges(
        self, conn, head: Mapping[str, Any], vid: uuid.UUID, doc: Mapping[str, Any]
    ) -> list[SyncedEdge]:
        if withheld(doc["security_level"]):
            return []
        await open_rechecks(conn, head["doc_id"])
        edges = rule_edges(head)
        if not edges:
            return []
        # 이름 칸에도 문서 번호: 가리키는 문서가 A급이면 그 제목이 지식 표에 남음(12차 5절 1)
        rows = await conn.fetch(
            INSERT_SQL,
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
            for r in rows if r["is_active"]
        ]
