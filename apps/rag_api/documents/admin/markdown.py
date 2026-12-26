"""글로 바꾼 판을 Markdown 파일로 받음. PDF 만 가진 사람이 잘못 바뀐 글을 고쳐 그대로 다시 올리는 길.

그 판을 올린 사람과 검수할 수 있는 사람만 받고, 둘 다 문서의 **지금** 열람 값과 A급 규칙을 지나야 합니다. 소속 밖 A급은
관리자도 받지 못합니다. 이 파일은 고쳐 다시 올리라고 주는 것인데, 소속 밖 A급은 관리자도 새 판을 올리지 못합니다(16차 4절 #2).
내용은 검수 화면의 변경점으로 봅니다(19차 1절 2).
"""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.documents.admin.common import (
    DIFF_VERSION_SQL,
    GET_DOC_SQL,
    _review_access,
    _review_version_changed,
    scope_predicate,
    valid_pending_doc_type,
)
from rag_api.documents.service import HEAD_CHARS, audit_later, denial_detail, not_found
from rag_api.knowledge_engine.acl import visible_set
from rag_shared.policy import denial_reason
from rag_shared.source_header import render_upload
from rag_shared.sql import Sql, render
from rag_shared.upload_formats import MARKDOWN
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import DocumentWorkflowPolicy, evaluate_review

STATUSES = ("pending_review", "rejected")
VIA = "version_markdown"  # 감사의 경로


@dataclass(frozen=True)
class Reader:
    """누가, 어떤 회사 규칙 아래에서 받는지. `trace_id` · `ip` 는 감사에 남김."""
    ctx: AuthContext
    policy: DocumentWorkflowPolicy
    trace_id: str
    ip: str | None


def _denied_reason(ctx: AuthContext, doc: Mapping[str, Any], target: Mapping[str, Any]) -> str | None:
    """막는 까닭(감사의 `reason`). 문서의 지금 열람 부서에 들지 않거나, 문서 · 판 가운데 하나라도 소속 밖 A급이거나, 머리말을 못 읽음."""
    if reason := _review_access(ctx, doc, target).reason:
        return reason
    depts = visible_set(ctx)
    return None if depts is None or set(depts) & set(doc["allowed_depts"]) else denial_reason(doc["security_level"])


def _check_reviewer(policy: DocumentWorkflowPolicy, ctx: AuthContext, doc: Mapping[str, Any], target: Mapping[str, Any]) -> None:
    """올린 사람이 아니면 변경점 조회와 같은 판정."""
    if target["uploaded_by"] == ctx.user_id:
        return
    decision = evaluate_review(policy, ctx, doc_dept_owner=doc["dept_owner"], doc_type=doc["doc_type"],
                               pending_doc_type=valid_pending_doc_type(split_header(target["head"])[0]),
                               uploaded_by=target["uploaded_by"], action="view")
    if not decision.allowed:
        raise ApiError(403, decision.error_code, decision.message)


async def get_version_markdown(pool, doc_id: str, version_id: UUID, reader: Reader) -> tuple[str, str]:
    """(파일 이름, 다시 올릴 수 있는 글). 글은 개인정보를 가린 본문."""
    ctx, trace_id, ip = reader.ctx, reader.trace_id, reader.ip
    reviewable = scope_predicate(ctx, policy=reader.policy, include_designated=True, require_pending_for_designated=False,
                                 exclude_outside_grade_a=False)
    scope = Sql("(") + reviewable + Sql(" OR EXISTS (SELECT 1 FROM document_version mine WHERE mine.doc_id = d.doc_id"
                                        " AND mine.version_id = $? AND mine.uploaded_by = $?))", (version_id, ctx.user_id))
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
        doc = await conn.fetchrow(sql, *args)
        sql, args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=version_id, head=HEAD_CHARS)
        target = await conn.fetchrow(sql, *args)
    if doc is None or target is None:
        raise not_found()
    if reason := _denied_reason(ctx, doc, target):
        audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, VIA, reason, trace_id), ip)
        raise not_found()
    _check_reviewer(reader.policy, ctx, doc, target)
    if target["source_format"] == MARKDOWN or target["pii_purged_at"] is not None:
        raise not_found()
    if target["version_status"] not in STATUSES:
        raise _review_version_changed(target["version_status"])
    text = render_upload(doc, target["raw_markdown"], effective_from=target["effective_from"], effective_to=target["effective_to"])
    audit_later(pool, trace_id, ctx.user_id, {
        "doc_id": doc_id, "version_id": str(version_id), "doc_version": target["doc_version"],
        "security_level": doc["security_level"], "via": VIA, "trace_id": trace_id}, ip, action="doc_view")
    return f"{doc_id}_{target['doc_version']}.md", text
