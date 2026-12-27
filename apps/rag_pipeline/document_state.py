"""워커가 계획을 세우고 다시 견주는 문서의 지금 상태를 PostgreSQL 에서 읽음(pipeline.md §4.4)."""
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from rag_shared.embedding import version_embed_text
from rag_shared.processing import Previous
from rag_shared.version_header import body_of, own_header, split_header


@dataclass(frozen=True)
class State:
    """전제 다시 확인에 견주는 문서 상태(§4.4 ⑤-2). 문서가 없으면 `None`."""
    current_version_id: Any
    latest_content_hash: str
    used_versions: tuple[str, ...]
    pending_review_id: Any
    allowed_depts: tuple[str, ...]
    security_level: str
    dept_owner: str
    doc_type: str


async def read_state(conn, doc_id: str, *, lock: bool = False) -> tuple[State | None, Previous | None, dict | None]:
    """(견줄 상태, 처리 함수의 직전 상태, 문서 행). `lock` 이면 문서 행을 FOR UPDATE 로 잠금(경계 계약 1.4)."""
    doc = await conn.fetchrow("SELECT doc_id, title, doc_type, dept_owner, allowed_depts, security_level, classification_method,"
                              " current_version_id, is_admin_review_needed, review_reason FROM document WHERE doc_id = $1" + (" FOR UPDATE" if lock else ""), doc_id)
    if doc is None:
        return None, None, None
    versions = await conn.fetch("SELECT version_id, doc_version, content_hash, version_status FROM document_version WHERE doc_id = $1"
                                " ORDER BY fn_parse_doc_version_key(doc_version) DESC, created_at DESC", doc_id)
    latest = versions[0]["content_hash"] if versions else ""
    pending = next((v["version_id"] for v in versions if v["version_status"] == "pending_review"), None)
    state = State(doc["current_version_id"], latest, tuple(v["doc_version"] for v in versions), pending, tuple(doc["allowed_depts"]),
                  doc["security_level"], doc["dept_owner"], doc["doc_type"])
    prev = Previous(latest, state.used_versions, allowed_depts=state.allowed_depts)
    return state, prev, dict(doc)


async def reusable_embeddings(conn, version_id) -> dict[str, list[float]]:
    """직전 현행 판 조각의 임베딩 입력 글 → 벡터(경계 계약 3.5, 같은 글이면 다시 계산하지 않음)."""
    if version_id is None:
        return {}
    raw = await conn.fetchval("SELECT raw_markdown FROM document_version WHERE version_id = $1", version_id)
    meta, _ = split_header(raw or "")
    rows = await conn.fetch("SELECT section_path, content, embedding::text AS e FROM chunk WHERE version_id = $1", version_id)
    return {version_embed_text(meta, r["section_path"], r["content"]): json.loads(r["e"]) for r in rows}


async def stored_texts(conn, doc_id: str, current_version_id) -> tuple[dict, str | None]:
    """(가장 최근 판의 머리말, 현행 판의 저장된 본문). 가장 최근 판은 상태와 관계없음(`read_state` 와 같은 차례). 현행 판이 없으면 본문은 None."""
    current = await conn.fetchval("SELECT raw_markdown FROM document_version WHERE version_id = $1", current_version_id)
    raw = await conn.fetchval("SELECT raw_markdown FROM document_version WHERE doc_id = $1"
                              " ORDER BY fn_parse_doc_version_key(doc_version) DESC, created_at DESC LIMIT 1", doc_id)
    return own_header(raw, doc_id), None if current is None else body_of(current)


@dataclass(frozen=True)
class Finished:
    """같은 계보에서 이미 끝난(done · skipped) 원본 판."""
    version_id: str
    purged: bool  # 퇴사자 폐기가 지웠거나 사람이 없다고 확인한 원본: 저장소의 목록에 없는 것이 맞음
    accepted_at: datetime

    def newer_than(self, job, order: Sequence[str]) -> bool:
        """이 작업의 판보다 새 판인가. 차례는 저장소의 것이고, 지운 원본은 저장소에 차례가 없어 접수한 차례로 봄. 그 밖에 목록에 없는 것은 목록을 읽은 뒤 올라온 판."""
        if self.version_id in order:
            return job.object_version not in order or order.index(self.version_id) < order.index(job.object_version)
        return not self.purged or job.accepted_at is None or self.accepted_at > job.accepted_at


async def finished_versions(conn, lineage: str) -> list[Finished]:
    # original_gone_at 은 칸이 없는 DB(증분 20261227_11 전)에서도 NULL 로 읽힘
    rows = await conn.fetch(
        "SELECT i.object_version_id, to_jsonb(i) ->> 'original_gone_at' IS NOT NULL AS purged, i.created_at AS accepted_at"
        " FROM pipeline_job_result r JOIN document_intake i ON i.intake_id = r.intake_id"
        " WHERE r.doc_lineage_key = $1 AND r.outcome IN ('done', 'skipped') AND i.kind = 'ingest'",  # 지움의 접수에는 저장소에 없는 판 번호가 적힘
        lineage,
    )
    return [Finished(r["object_version_id"], r["purged"], r["accepted_at"]) for r in rows]
