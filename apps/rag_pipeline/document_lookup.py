"""이미 있는 문서를 PostgreSQL 에서 읽음(접수의 권한 판정과, 개정에서 이을 앞 판의 값)."""
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from rag_shared.source_header import kept_values


@dataclass(frozen=True)
class DocInfo:
    """이미 있는 문서의 권한 · 워크플로우 판정에 쓰는 값."""
    dept_owner: str
    allowed_depts: tuple[str, ...]
    security_level: str
    doc_type: str = "official_policy"
    has_pending_review: bool = False
    is_published: bool = True  # 현행 판이 있음
    replaced_by: str | None = None  # 이 양식을 대신한 사규


LookupDoc = Callable[[str], Awaitable[DocInfo | None]]


def pg_lookup(pool) -> LookupDoc:
    """이미 있는 문서의 소관 부서·허용 부서·보안 등급·문서 유형·검수 대기 여부·게시 여부·대신한 사규(PostgreSQL)."""
    async def lookup(doc_id: str) -> DocInfo | None:
        row = await pool.fetchrow(
            """
            SELECT d.dept_owner, d.allowed_depts, d.security_level, d.doc_type, d.current_version_id IS NOT NULL AS is_published, d.replaced_by_doc_id,
                   EXISTS (
                       SELECT 1 FROM document_version v
                       WHERE v.doc_id = d.doc_id AND v.version_status = 'pending_review'
                   ) AS has_pending_review
            FROM document d
            WHERE d.doc_id = $1
            """,
            doc_id,
        )
        return (
            DocInfo(
                row["dept_owner"],
                tuple(row["allowed_depts"]),
                row["security_level"],
                row["doc_type"],
                bool(row["has_pending_review"]),
                row["is_published"],
                row["replaced_by_doc_id"],
            )
            if row
            else None
        )
    return lookup


def pg_previous(pool) -> Callable[[str], Awaitable[Mapping[str, Any]]]:
    """개정에서 이을 값(PostgreSQL). 볼 수 있다고 판정한 문서에만 부름.
    앞 판은 현행 판 → 마지막으로 게시됐던(archived) 판 → 가장 최근 판(한 번도 게시되지 않은 문서).
    되돌리기 · 되살리기는 옛 번호의 판을 다시 게시하므로 번호가 아니라 그 판의 작업이 끝난 시각으로 고름."""
    # shortcut: 작업 결과가 보관 기간이 지나 지워지면 번호가 가장 큰 archived 판을 고름, 게시 시각을 판에 기록하게 되면 바꿈
    async def previous(doc_id: str) -> Mapping[str, Any]:
        row = await pool.fetchrow(
            """
            SELECT d.doc_id, d.title, d.doc_type, d.source_tier, d.knowledge_pack, d.dept_owner, d.allowed_depts, v.raw_markdown,
                   v.version_status IN ('active', 'archived') AS published
            FROM document d
            JOIN document_version v ON v.doc_id = d.doc_id
            WHERE d.doc_id = $1
            ORDER BY v.version_id IS NOT DISTINCT FROM d.current_version_id DESC, v.version_status = 'archived' DESC,
                     (SELECT max(r.finished_at) FROM pipeline_job_result r
                      WHERE r.doc_lineage_key = d.doc_id AND r.version_id = v.version_id AND r.outcome = 'done') DESC NULLS LAST,
                     fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
            LIMIT 1
            """,
            doc_id,
        )
        return kept_values(row, row["raw_markdown"], published=row["published"]) if row else {}
    return previous
