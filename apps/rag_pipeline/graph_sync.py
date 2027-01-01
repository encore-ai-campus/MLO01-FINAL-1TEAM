"""쓰기 측 그래프 투영 포트(`GraphSync`)와 PostgreSQL 기본 구현(`PgGraphSync`).

문서 게시·복원·승인 트랜잭션 안에서, 현행 포인터를 새 판으로 옮긴 뒤에 부릅니다. 규칙 엣지(`rule_edges`)를 `knowledge_assertion` 에 넣고
켜진 채로 들어간 것의 `assertion_id` 를 `SyncedEdge` 로 돌려줍니다. 등록된 충돌 쌍은 만들지 않고 "다시 확인" 할 일만 엽니다.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
import uuid

from rag_pipeline.law_links import law_names, link_laws
from rag_pipeline.rule_rows import SourceVersion, insert_rule_rows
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


class PgGraphSync:
    """실시간 규칙 엣지(경계 계약 4.9): 새 판 머리말로 만듦. 이전 판의 엣지는 포인터를 옮길 때
    트리거(fn_sync_doc_acl_to_semantics)가 끔. A급은 만들지 않음(fn_block_grade_a_semantic_leak 가 막음).
    본문이 가리키는 법령(`references`)도 여기서 넣지만 그래프 저장소에는 넣지 않으므로 돌려주지 않음."""

    async def sync_rule_edges(
        self, conn, head: Mapping[str, Any], vid: uuid.UUID, doc: Mapping[str, Any]
    ) -> list[SyncedEdge]:
        if withheld(doc["security_level"]):
            return []
        await open_rechecks(conn, head["doc_id"])
        source = SourceVersion(head["doc_id"], vid, doc["security_level"], doc["allowed_depts"])
        await link_laws(conn, source, await law_names(conn), await conn.fetchval("SELECT raw_markdown FROM document_version WHERE version_id = $1", vid))
        edges = rule_edges(head)
        if not edges:
            return []
        rows = await insert_rule_rows(conn, source, [(*edge, None) for edge in edges])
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
