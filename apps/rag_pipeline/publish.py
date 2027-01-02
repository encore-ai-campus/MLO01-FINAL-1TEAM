"""문서 행 · 판 · 청크를 넣고 현행으로 가리키는 자리(경계 계약 4.2). 워커의 게시 · 승인 · 복원과 팩 설치가 같이 씀.

모두 부르는 쪽 트랜잭션 안에서, 사전을 공유로 잠근 뒤(`lock_dictionary`)에 부름. 무엇을 게시할지(접수 · 열람 범위 · 검수 · 더 새 판)와
날짜 · 분기는 부르는 쪽이 정해 넘김.
"""
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from rag_pipeline import document_pii
from rag_pipeline.chunk_history import demote_version_chunks
from rag_pipeline.document_pii import DocumentPii
from rag_pipeline.index_dictionary import IndexDictionary, version_index_inputs
from rag_shared.chunking import Chunk
from rag_shared.policy.protection import withheld
from rag_shared.review_tasks import DocTask, close_task, refresh_flags
from rag_shared.source_check import RULE, TEMPLATE, security_level
from rag_shared.tokenize import tsv_source
from rag_shared.upload_formats import MARKDOWN
from rag_shared.version_header import REPLACES_KEY, render_header

log = logging.getLogger(__name__)
PIPELINE = "pipeline"  # 판의 `source_origin`. 사규 빌더의 발행은 `builder`
MANUAL = "manual_frontmatter"  # 머리말을 사람이 적은 문서의 분류 방법
AUTO = "auto_dict_rule"  # 이관하며 용어 사전으로 정한 것


@dataclass(frozen=True)
class Review:
    """판 머리말의 분류 칸. 기본값은 사람이 머리말을 적은 문서."""
    method: str = MANUAL
    confidence: float = 1.0
    reason: str | None = None


@dataclass(frozen=True)
class NewVersion:
    version_id: uuid.UUID
    doc_version: str
    content_hash: str
    head: Mapping[str, Any]  # `version_head` 의 값
    body: str
    sync_quarter: str
    intake_id: uuid.UUID | None = None
    uploaded_by: uuid.UUID | None = None
    source_format: str = MARKDOWN
    convert_warnings: tuple[str, ...] = ()  # 바꾸며 달라지거나 빠진 것과 걸린 개인정보(코드 · 개수 · 쪽). 판이 있는 동안 남음
    source_origin: str = PIPELINE
    pii: DocumentPii = DocumentPii()


@dataclass(frozen=True)
class ChunkOwner:
    """청크가 붙을 판과 색인 값(제목 · 열람 값)을 읽을 자리. 검수 대기 판은 `chunk_history` 에 들어감."""
    doc_id: str
    version_id: uuid.UUID
    head: Mapping[str, Any]
    document: Mapping[str, Any]
    pending: bool = False


def version_head(meta: Mapping[str, Any], access: Mapping[str, Any], start: date, review: Review = Review()) -> dict[str, Any]:
    """판 머리말(5.1). `access` 는 그 판이 따를 등급 · 허용 부서."""
    return {**meta, "security_level": access["security_level"], "allowed_depts": list(access["allowed_depts"]),
            "effective_from": start.isoformat(), "classification_method": review.method,
            "confidence_score": review.confidence, "review_reason": review.reason,
            "source_org": meta.get("source_org") or None, "source_url": meta.get("source_url") or None,
            "required_form_id": meta.get("required_form_id") or None}


async def insert_document(conn, meta: Mapping[str, Any], sync_quarter: str, review: Review = Review()) -> bool:
    """새 문서 행. 같은 번호가 이미 있으면 아무것도 바꾸지 않고 False."""
    return await conn.fetchval(
        "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level,"
        " classification_method, sync_quarter, is_admin_review_needed, review_reason)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)"
        " ON CONFLICT (doc_id) DO NOTHING RETURNING doc_id", meta["doc_id"], meta["title"], meta["doc_type"], meta["source_tier"],
        meta["knowledge_pack"], meta["dept_owner"], meta["allowed_depts"], security_level(meta), review.method, sync_quarter,
        review.reason is not None, review.reason) is not None


async def insert_version(conn, version: NewVersion, *, pending: bool = False) -> None:
    head = version.head
    raw = render_header(head) + version.body
    await conn.execute(
        "INSERT INTO document_version (version_id, doc_id, doc_version, sync_quarter, source_origin, source_intake_id, uploaded_by,"
        " raw_markdown, content_hash, version_status, effective_from, effective_to, source_org, source_url,"
        " source_format, convert_warnings)"
        " VALUES ($1, $2, $3, $4, $16, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)",
        version.version_id, head["doc_id"], version.doc_version, version.sync_quarter, version.intake_id, version.uploaded_by,
        raw, version.content_hash, "pending_review" if pending else "active",
        date.fromisoformat(head["effective_from"]), date.fromisoformat(head["effective_to"]) if head.get("effective_to") else None,
        head["source_org"], head["source_url"], version.source_format, list(version.convert_warnings), version.source_origin)
    await document_pii.save(conn, version.version_id, raw, version.pii)


async def insert_chunks(conn, owner: ChunkOwner, chunks: Sequence[Chunk], vectors: Sequence[Sequence[float] | str]) -> None:
    """`vectors` 는 청크와 같은 순서. 글이면 `halfvec` 의 글자 꼴."""
    dictionary = await IndexDictionary.load(conn)
    title, acl = version_index_inputs(owner.head, owner.document, pending=owner.pending)
    rows = []
    for c, vector in zip(chunks, vectors, strict=True):
        source = tsv_source(title, c.section_path, c.content)
        concepts = dictionary.concepts(source, *acl)
        rows.append((c.chunk_id, owner.doc_id, owner.version_id, int(c.chunk_id.rsplit("::c", 1)[1]), c.section_path, c.content,
                     source, vector if isinstance(vector, str) else str(list(vector)), concepts, dictionary.version))
    await conn.executemany(
        f"INSERT INTO {'chunk_history' if owner.pending else 'chunk'} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv,"
        " embedding, concept_ids, applied_dict_version) VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec, $9, $10)",
        rows)


async def retire(conn, doc_id: str, version_id: uuid.UUID, *, end: date | None = None) -> None:
    """현행 판을 닫음(종료일이 지남 · 원본이 지워짐): 지난 판이 되고, 청크를 내리고, 열린 분기 점검은 필요가 없어짐. `end` 가 없으면 종료일 그대로."""
    await conn.execute("UPDATE document_version SET version_status = 'archived', effective_to = coalesce($2, effective_to) WHERE version_id = $1", version_id, end)
    await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", doc_id)
    await demote_version_chunks(conn, doc_id, version_id)
    await close_task(conn, DocTask("quarterly_overdue", doc_id))
    await refresh_flags(conn, doc_id)


async def link_replaced(conn, head: Mapping[str, Any], doc: Mapping[str, Any], trace_id: str | None) -> None:
    """게시한 판이 표준 양식을 대신하면 그 양식에 연결을 남김(04 ERD v2.5 89줄). 양식은 그대로 게시돼 있고, 사규가 내려가도 연결은 이력으로 남음.
    그사이 다른 사규가 먼저 대신했으면 덮지 않음: 칸이 하나라 앞의 이력이 지워짐."""
    template = head.get(REPLACES_KEY)
    if not template or head.get("doc_type") != RULE:
        return
    if withheld(doc["security_level"]):
        return
    linked = await conn.fetchval("UPDATE document SET replaced_by_doc_id = $2 WHERE doc_id = $1 AND doc_type = $3"
                                 " AND (replaced_by_doc_id IS NULL OR replaced_by_doc_id = $2) RETURNING doc_id", template, head["doc_id"], TEMPLATE)
    if linked is None:
        log.warning("대신할 양식을 이미 다른 사규가 대신함: 연결하지 않고 게시함", extra={"event": "worker.replaces_taken", "trace_id": trace_id, "code": "WARN:REPLACES_TAKEN"})


async def point_to_version(conn, vid: uuid.UUID, head: Mapping[str, Any], sync_quarter: str) -> None:
    """문서의 현행 포인터 · 메타를 이 판의 머리말대로 옮기고 버림을 풂."""
    await conn.execute(
        "UPDATE document SET current_version_id = $2, title = $3, doc_type = $4, source_tier = $5,"
        " knowledge_pack = $6, classification_method = $7, sync_quarter = $8,"
        " is_abandoned = FALSE, abandoned_at = NULL WHERE doc_id = $1",
        head["doc_id"], vid, head["title"], head["doc_type"], head["source_tier"], head["knowledge_pack"], head["classification_method"], sync_quarter)
