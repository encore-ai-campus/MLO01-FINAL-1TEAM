"""문서 관리의 문서와 판 하나를 번호로 읽음(APP · 접수 앱 공용). SQL 은 모두 `{scope}`(회사 규칙으로 보이는 문서, `version_access.manageable_docs`)를 강제함."""
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from rag_shared.errors import ApiError
from rag_shared.policy.document_view import not_view_sql, view_sql
from rag_shared.policy.protection import denial_reason
from rag_shared.policy.version_access import DocAccess, check_can_review, manageable_docs, review_access
from rag_shared.sql import Sql, render
from rag_shared.version_header import HEAD_CHARS

# last_published_version_id: 지금 게시 중이거나 마지막으로 게시된 판, 현행이 아닌 동안 열람 값이 넓어졌으면 NULL(DB 트리거만 씀). 칸이 없는 DB(증분 20261226_03 전)에서도 NULL 로 읽힘
GET_DOC_SQL = """
SELECT (to_jsonb(d) ->> 'last_published_version_id')::uuid AS last_published_version_id, d.doc_id, d.title, d.doc_type, d.dept_owner, d.security_level, d.allowed_depts,
       d.is_discoverable, d.review_reason, d.is_admin_review_needed, d.last_verified_at,
       d.current_version_id, d.is_abandoned, d.abandoned_at, d.updated_at, d.replaced_by_doc_id
FROM document d
WHERE {scope} AND d.doc_id = {doc_id}
"""

DIFF_VERSION_SQL = """
SELECT v.version_id, v.doc_id, v.doc_version, v.version_status, v.effective_from,
       v.effective_to, v.created_at, v.uploaded_by, v.content_hash, v.source_format, v.pii_purged_at, v.raw_markdown, left(v.raw_markdown, {head}) AS head,
       (SELECT i.via FROM document_intake i WHERE i.intake_id = v.source_intake_id) AS via
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = {doc_id} AND v.version_id = {version_id}
"""


def not_found() -> ApiError:
    return ApiError(404, "NOT_FOUND", "문서를 찾을 수 없습니다.")


def review_version_changed(version_status: str) -> ApiError:
    return ApiError(
        409,
        "REVIEW_VERSION_CHANGED",
        "검수 대기 상태가 바뀐 판입니다.",
        {"detail": {"version_status": version_status}},
    )


async def unseen_reason(conn, who: DocAccess, doc_id: str) -> str | None:
    """그 번호로 관리할 문서를 찾지 못했을 때: 볼 수 없는 문서면 감사의 까닭(소관이 아니어도), 소관이 아니거나 없는 문서면 None.
    셋의 조회 횟수가 같도록 까닭과 상관없이 한 번 읽음."""
    sql, args = render(GET_DOC_SQL, scope=not_view_sql(who.reader.view), doc_id=doc_id)
    unseen = await conn.fetchrow(sql, *args)
    return None if unseen is None else denial_reason(unseen["security_level"])


class Unseen(Exception):
    """있지만 볼 수 없는 문서나 판. 부르는 앱이 까닭을 감사(`acl_denied`)에 남기고 없는 문서와 같은 404 로 답함."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


async def version_to_rework(conn, who: DocAccess, doc_id: str, version_id: UUID) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """고쳐 다시 올리라고 주는 판 하나: (문서, 판). 그 판을 올린 사람과 검수할 수 있는 사람만이고, 둘 다 문서의 **지금** 열람 값과 그 판의
    머리말로 볼 수 있어야 함. 소속 밖 A급은 관리자도 새 판을 올리지 못하므로(16차 4절 #2) 받지 못함. 한 트랜잭션 안에서 부름."""
    reviewable = manageable_docs(who, review=True, pending=False)
    scope = Sql("(") + reviewable + Sql(" OR EXISTS (SELECT 1 FROM document_version mine WHERE mine.doc_id = d.doc_id"
                                        " AND mine.version_id = $? AND mine.uploaded_by = $?)) AND ", (version_id, who.ctx.user_id)) + view_sql(who.reader.view)
    sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
    doc = await conn.fetchrow(sql, *args)
    sql, args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=version_id, head=HEAD_CHARS)
    target = await conn.fetchrow(sql, *args)
    reason = await unseen_reason(conn, who, doc_id) if doc is None else None  # 볼 수 없으면 검수를 지나가는 관리자도 막힘
    if target is not None:
        reason = review_access(who.reader, doc, target).reason  # 그 판의 머리말도
    if reason:
        raise Unseen(reason)
    if target is None:
        raise not_found()
    if target["uploaded_by"] != who.ctx.user_id:
        check_can_review(who, doc, target)
    return doc, target
