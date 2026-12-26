"""글로 바꾼 판을 Markdown 파일로 받음. PDF 만 가진 사람이 잘못 바뀐 글을 고쳐 그대로 다시 올리는 길.

그 판을 올린 사람과 검수할 수 있는 사람만 받고, 둘 다 문서의 **지금** 열람 값과 그 판의 머리말로 볼 수 있어야 합니다. 소속 밖 A급은
관리자도 받지 못합니다. 이 파일은 고쳐 다시 올리라고 주는 것인데, 소속 밖 A급은 관리자도 새 판을 올리지 못합니다(16차 4절 #2).
내용은 검수 화면의 변경점으로 봅니다(19차 1절 2).
"""
from uuid import UUID

from rag_api.documents.admin.access import Access, _review_access, check_can_review, manageable_docs, review_level
from rag_api.documents.admin.common import DIFF_VERSION_SQL, GET_DOC_SQL, _review_version_changed, unseen_reason
from rag_api.documents.service import HEAD_CHARS, audit_later, not_found
from rag_shared.policy.document_view import in_own_dept, view_sql
from rag_shared.source_header import render_upload
from rag_shared.sql import Sql, render
from rag_shared.upload_formats import MARKDOWN

STATUSES = ("pending_review", "rejected")
VIA = "version_markdown"  # 감사의 경로


async def get_version_markdown(pool, doc_id: str, version_id: UUID, who: Access) -> tuple[str, str]:
    """(파일 이름, 다시 올릴 수 있는 글). 글은 개인정보를 가린 본문."""
    ctx, trace_id, ip = who.ctx, who.trace_id, who.ip
    reviewable = manageable_docs(who, review=True, pending=False)
    scope = Sql("(") + reviewable + Sql(" OR EXISTS (SELECT 1 FROM document_version mine WHERE mine.doc_id = d.doc_id"
                                        " AND mine.version_id = $? AND mine.uploaded_by = $?)) AND ", (version_id, ctx.user_id)) + view_sql(who.reader.view)
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
        doc = await conn.fetchrow(sql, *args)
        sql, args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=version_id, head=HEAD_CHARS)
        target = await conn.fetchrow(sql, *args)
        if doc is None:  # 볼 수 없으면 검수를 지나가는 관리자도 막힘
            raise who.not_opened(pool, doc_id, VIA, await unseen_reason(conn, who, doc_id))
    if target is None:
        raise not_found()
    if reason := _review_access(who.reader, doc, target).reason:  # 그 판의 머리말도
        raise who.hide(pool, doc_id, VIA, reason)
    if target["uploaded_by"] != ctx.user_id:
        check_can_review(who, doc, target)
    if target["source_format"] == MARKDOWN or target["pii_purged_at"] is not None:
        raise not_found()
    if target["version_status"] not in STATUSES:
        raise _review_version_changed(target["version_status"])
    text = render_upload(doc, target["raw_markdown"], effective_from=target["effective_from"], effective_to=target["effective_to"])
    audit_later(pool, trace_id, ctx.user_id, {
        "doc_id": doc_id, "version_id": str(version_id), "doc_version": target["doc_version"],
        "security_level": review_level(doc, target), "via": VIA, "own_dept": in_own_dept(ctx, doc["dept_owner"]), "trace_id": trace_id}, ip, action="doc_view")
    return f"{doc_id}_{target['doc_version']}.md", text
