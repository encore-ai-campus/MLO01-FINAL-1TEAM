"""글로 바꾼 판을 Markdown 파일로 받음. PDF 만 가진 사람이 잘못 바뀐 글을 고쳐 그대로 다시 올리는 길.

받는 사람은 `rag_shared.version_lookup.version_to_rework`(원본 받기와 같음). 소속 밖 A급은 관리자도 받지 못하고 내용은 검수 화면의 변경점으로 봅니다(19차 1절 2).
"""
from uuid import UUID

from rag_api.documents.admin.access import Access, review_level
from rag_api.shared.access_audit import audit_later
from rag_shared.source_header import render_upload
from rag_shared.upload_formats import MARKDOWN
from rag_shared.version_lookup import Unseen, not_found, review_version_changed, version_to_rework
from rag_shared.view_audit import Opened

STATUSES = ("pending_review", "rejected")
VIA = "version_markdown"  # 감사의 경로


async def get_version_markdown(pool, doc_id: str, version_id: UUID, who: Access) -> tuple[str, str]:
    """(파일 이름, 다시 올릴 수 있는 글). 글은 저장된 본문이라, 반려된 판은 걸린 개인정보의 자리가 `●`."""
    ctx, trace_id, ip = who.ctx, who.trace_id, who.ip
    try:
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            doc, target = await version_to_rework(conn, who, doc_id, version_id)
    except Unseen as e:
        raise who.hide(pool, doc_id, VIA, e.reason) from None
    if target["source_format"] == MARKDOWN or target["pii_purged_at"] is not None:
        raise not_found()
    if target["version_status"] not in STATUSES:
        raise review_version_changed(target["version_status"])
    text = render_upload(doc, target["raw_markdown"], effective_from=target["effective_from"], effective_to=target["effective_to"])
    opened = Opened(doc_id, doc["dept_owner"], version_id, target["doc_version"], review_level(doc, target), VIA)
    audit_later(pool, trace_id, ctx.user_id, opened.detail(ctx, trace_id), ip, action="doc_view")
    return f"{doc_id}_{target['doc_version']}.md", text
