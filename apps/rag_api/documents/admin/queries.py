"""문서 관리 조회 3종(목록 · 상세 · 변경점, documents_admin.md §3)."""
import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any
from uuid import UUID

from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import (
    AdminDocumentDetailResponse,
    AdminDocumentListResponse,
    AdminDraftDocument,
    AdminVersionItem,
    DiffFrontmatter,
    DiffVersionRef,
    DocumentListQuery,
    LastRejection,
    RestoreJobSummary,
    ArchivedRejection,
    SupersededRejection,
    VersionDiffResponse,
    VersionRejection,
)
from rag_api.documents.admin.access import (
    Access,
    VIA_REVIEW,
    _review_access,
    can_view_version_rejection,
    check_can_review,
    manageable_docs,
    pending_version,
    review_level,
)
from rag_api.documents.admin.common import (
    DETAIL_VERSIONS_SQL,
    DIFF_VERSION_SQL,
    GET_DOC_SQL,
    LIST_DOCS_SQL,
    RESTORE_JOB_SQL,
    VERSIONS_FOR_DOCS_SQL,
    _classify_reason,
    _escape_like,
    _find_pending,
    _is_current_version,
    _meta_date,
    _review_version_changed,
    _to_kst,
    unseen_reason,
)
from rag_api.documents.admin.findings import FINDINGS_SQL, in_lines
from rag_api.documents.admin.view import build_document
from rag_api.documents.compare import diff_markdown
from rag_api.documents.service import HEAD_CHARS, Opened, not_found
from rag_api.knowledge.candidate_lines import for_review
from rag_api.shared.access_audit import audit_later
from rag_shared import audit
from rag_shared.current_version import today_kst
from rag_shared.policy.document_view import view_sql
from rag_shared.policy.permission import Action, decide, permitted
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.source_check import SECURITY_LEVELS
from rag_shared.sql import Sql, render
from rag_shared.version_header import body_of, split_header
from rag_shared.workflow_policy import can_open_review, evaluate_review


def _pending_meta(versions: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """대기 판의 머리말. 목록 시간의 대부분이 이 읽기라 문서마다 한 번만 읽음."""
    pending = _find_pending(versions)
    return split_header(pending["head"])[0] if pending is not None else {}


def reviewable(who: Access, doc: Mapping[str, Any], pending: Mapping[str, Any], meta: Mapping[str, Any]) -> bool:
    """변경점을 열 수 있는 대기 판만 검수 목록에 둠: 검수 화면 권한(`_review_access`)과, 문서와 대기 판의 종류 · 등급을 둘 다 보는 검수 규칙."""
    if _review_access(who.reader, doc, pending, meta).blocked:
        return False
    return can_open_review(who.review, doc, pending_version(doc, pending, meta))


async def list_documents(
    pool,
    query: DocumentListQuery,
    who: Access,
    cycle: DocumentReviewCycle,
    *,
    today: date | None = None,
) -> AdminDocumentListResponse:
    """3.1 문서 관리 목록. 업무 팩으로 거르지 않음."""
    if query.view != "review" and not permitted(who.manage, Action.BROWSE):
        raise ApiError(403, "ROLE_REQUIRED", "검수 대기 목록(view=review)만 조회할 수 있습니다.")
    day, trace_id = today or today_kst(), who.trace_id
    scope = manageable_docs(who, review=query.view == "review")
    extra = Sql("")
    if query.dept_owner is not None and who.manage.beyond_own_dept:  # 자기 부서만 관리하면 무시(명세 3.1)
        extra += Sql(" AND d.dept_owner = $?", (query.dept_owner,))
    if query.q:
        pattern = f"%{_escape_like(query.q)}%"
        extra += (
            Sql(r" AND (d.doc_id ILIKE $? ESCAPE '\' OR (", (pattern,))
            + view_sql(who.reader.view, "d")
            + Sql(r" AND d.title ILIKE $? ESCAPE '\'))", (pattern,))
        )

    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(LIST_DOCS_SQL, scope=scope, extra=extra)
        doc_rows = await conn.fetch(sql, *args)
        if not doc_rows:
            return AdminDocumentListResponse(documents=[], trace_id=trace_id)

        doc_ids = [r["doc_id"] for r in doc_rows]
        v_sql, v_args = render(VERSIONS_FOR_DOCS_SQL, scope=scope, doc_ids=doc_ids, head=HEAD_CHARS)
        by_doc: dict[str, list] = defaultdict(list)
        for v in await conn.fetch(v_sql, *v_args):
            by_doc[v["doc_id"]].append(v)

        metas = {doc_id: _pending_meta(by_doc[doc_id]) for doc_id in doc_ids}
        built = [(r, build_document(r, by_doc[r["doc_id"]], day, cycle, who=who, pending_meta=metas[r["doc_id"]])) for r in doc_rows]

        if query.view == "draft":
            drafts = [(r, d) for r, d in built if d.state == "draft"]
            visible_versions = [
                v["version_id"]
                for r, _ in drafts
                for v in by_doc[r["doc_id"]]
                if v["version_status"] == "rejected" and can_view_version_rejection(who, r, v)
            ]
            rejections = await audit.latest_doc_rejections(conn, visible_versions)
            items: list[tuple[datetime | None, str, AdminDraftDocument]] = []
            for r, d in drafts:
                rej = rejections.get(d.doc_id)
                last_rej = (
                    LastRejection(reason=rej["reason"], rejected_at=_to_kst(rej["rejected_at"]))
                    if rej is not None
                    else None
                )
                item = AdminDraftDocument(**d.model_dump(), last_rejection=last_rej)
                items.append((last_rej.rejected_at if last_rej is not None else None, d.doc_id, item))
            # 반려 시각이 늦은 순(없는 건은 뒤로, 동률은 문서 ID 순)
            items.sort(key=lambda t: (t[0] is None, -(t[0].timestamp()) if t[0] is not None else 0.0, t[1]))
            return AdminDocumentListResponse(documents=[it for _, _, it in items], trace_id=trace_id)

    docs = [d for _, d in built]
    if query.view == "review":
        docs = [d for r, d in built if d.pending is not None and reviewable(who, r, _find_pending(by_doc[r["doc_id"]]), metas[r["doc_id"]])]
        docs.sort(key=lambda d: (d.pending.uploaded_at, d.doc_id))
    elif query.view == "expiring":
        docs = [d for d in docs if d.flags.expiring and d.current is not None and d.current.effective_to is not None]
        docs.sort(key=lambda d: (d.current.effective_to, d.doc_id))
    elif query.view == "unverified":
        docs = [d for d in docs if d.flags.unverified and d.verify_due_on is not None]
        docs.sort(key=lambda d: (d.verify_due_on, d.doc_id))
    else:
        docs.sort(key=lambda d: d.doc_id)
    return AdminDocumentListResponse(documents=docs, trace_id=trace_id)


def _rejection(version, info: dict | None, kept: list[tuple[datetime, datetime]]) -> VersionRejection | SupersededRejection | ArchivedRejection:
    """반려 감사가 없으면 더 새 판에 밀려난 것. 판을 만든 때의 감사가 DB 에 없으면 어느 쪽인지 모름."""
    if info is not None:
        return VersionRejection(reason=info["reason"], rejected_by=info["rejected_by"], rejected_at=_to_kst(info["rejected_at"]))
    return ArchivedRejection() if kept and version["created_at"] < kept[0][0] else SupersededRejection()


async def _replaced_by(conn, doc_id: str | None, who: Access) -> str | None:
    """대신한 사규의 번호. 게시돼 있고 이 사람이 볼 수 있을 때만: 업로드의 `409`(대신할 양식이 이미 있음)와 같은 조건."""
    if doc_id is None:
        return None
    sql, args = render("SELECT d.doc_id FROM document d WHERE d.doc_id = {doc_id} AND d.current_version_id IS NOT NULL AND {where}", doc_id=doc_id, where=view_sql(who.reader.view))
    return await conn.fetchval(sql, *args)


async def get_document(
    pool,
    doc_id: str,
    who: Access,
    cycle: DocumentReviewCycle,
    *,
    today: date | None = None,
) -> AdminDocumentDetailResponse:
    """3.2 문서 상세(모든 판 · 청크 존재 여부 · 반려 이력 · 진행 중인 복원 작업)."""
    day, trace_id = today or today_kst(), who.trace_id
    scope = manageable_docs(who, review=True)
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
        doc = await conn.fetchrow(sql, *args)
        if doc is None:
            raise who.not_opened(pool, doc_id, VIA_REVIEW, await unseen_reason(conn, who, doc_id))
        manages = decide(who.manage, Action.BROWSE, doc).allowed  # 아니면 검수하는 사람: 승인 작업만 보임

        v_sql, v_args = render(DETAIL_VERSIONS_SQL, scope=scope, doc_id=doc_id, head=HEAD_CHARS)
        ver_rows = await conn.fetch(v_sql, *v_args)

        visible_rej = {
            v["version_id"]
            for v in ver_rows
            if v["version_status"] == "rejected" and can_view_version_rejection(who, doc, v)
        }
        rej_map = await audit.version_rejections(conn, doc_id) if visible_rej else {}
        job_row = await conn.fetchrow(RESTORE_JOB_SQL, doc_id)
        job_audit = (
            await audit.get_restore_request_audit(conn, job_row["job_id"])
            if job_row is not None and not manages
            else None
        )

        replaced_by = await _replaced_by(conn, doc["replaced_by_doc_id"], who)
        # 반려 감사를 읽은 뒤에 읽음: 그 사이 분기가 떼어져도 옮겨진 것을 밀려난 것으로 보지 않음
        kept = await audit.partition_ranges(conn, "auth_audit_log")

    summary = build_document(doc, ver_rows, day, cycle, who=who)
    if job_row is not None and not manages:
        can_approve_doc = evaluate_review(who.review_policy, who.review, Action.APPROVE, doc) is None
        if not can_approve_doc or job_audit is None or job_audit["kind"] != "approve":
            job_row = None
    versions: list[AdminVersionItem] = []
    for v in ver_rows:
        rej_obj = _rejection(v, rej_map.get(str(v["version_id"])), kept) if v["version_id"] in visible_rej else None
        versions.append(
            AdminVersionItem(
                version_id=v["version_id"],
                doc_version=v["doc_version"],
                version_status=v["version_status"],
                effective_from=v["effective_from"],
                effective_to=v["effective_to"],
                created_at=_to_kst(v["created_at"]),
                has_chunks=bool(v["has_chunks"]),
                pii_purged=v["pii_purged_at"] is not None,
                source_format=v["source_format"],
                rejection=rej_obj,
            )
        )

    restore_job = (
        RestoreJobSummary(
            job_id=job_row["job_id"],
            state="processing" if job_row["job_status"] == "processing" else "queued",
        )
        if job_row is not None
        else None
    )
    return AdminDocumentDetailResponse(**summary.model_dump(), versions=versions, restore_job=restore_job, replaced_by_doc_id=replaced_by, trace_id=trace_id)


async def get_version_diff(
    pool,
    doc_id: str,
    version_id: UUID,
    who: Access,
    *,
    today: date | None = None,
) -> VersionDiffResponse:
    """3.3 검수 대기 판 변경점. 연 것은 `doc_view` 한 줄, 막힌 것은 `acl_denied` 만(볼 수 없는 문서 · 판은 `review_a` 설정 밖에서 404)."""
    day, trace_id = today or today_kst(), who.trace_id
    scope = manageable_docs(who, review=True)
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
        doc = await conn.fetchrow(sql, *args)
        if doc is None:
            raise who.not_opened(pool, doc_id, VIA_REVIEW, await unseen_reason(conn, who, doc_id))

        t_sql, t_args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=version_id, head=HEAD_CHARS)
        target = await conn.fetchrow(t_sql, *t_args)
        if target is None:
            raise not_found()

        access = _review_access(who.reader, doc, target)
        if access.blocked:
            raise who.hide(pool, doc_id, VIA_REVIEW, access.reason)

        if target["version_status"] != "pending_review":
            raise _review_version_changed(target["version_status"])

        target_meta, target_body = split_header(target["raw_markdown"])
        check_can_review(who, doc, target)

        base = None
        if doc["current_version_id"] is not None:
            b_sql, b_args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=doc["current_version_id"],
                                   head=HEAD_CHARS)
            cand = await conn.fetchrow(b_sql, *b_args)
            if cand is not None and _is_current_version(doc, cand, day):
                base = cand

        findings = await conn.fetch(FINDINGS_SQL, version_id)
        conflicts, read = await for_review(conn, who.reader.view, version_id, who.conflict_policy.departments)

    base_body = body_of(base["raw_markdown"]) if base is not None else None
    diff = await asyncio.to_thread(diff_markdown, base_body, target_body)
    findings = await asyncio.to_thread(in_lines, target["raw_markdown"], findings)

    fm_owner = target_meta.get("dept_owner")
    fm_allowed = target_meta.get("allowed_depts")
    fm_level = target_meta.get("security_level")
    frontmatter = DiffFrontmatter(
        dept_owner=fm_owner if isinstance(fm_owner, str) and fm_owner else doc["dept_owner"],
        allowed_depts=(
            fm_allowed
            if isinstance(fm_allowed, list) and all(isinstance(x, str) for x in fm_allowed)
            else list(doc["allowed_depts"])
        ),
        security_level=fm_level if fm_level in SECURITY_LEVELS else doc["security_level"],
        effective_from=_meta_date(target_meta.get("effective_from")) or target["effective_from"],
        review_reason=_classify_reason(target_meta, doc["review_reason"]),
    )

    # 연 사람이 누구든 대기 판의 본문을 읽은 것이라 늘 한 줄(22차 1-1: 응답 밖에서 쓰고, 못 써도 200)
    opened = Opened(doc_id, doc["dept_owner"], target["version_id"], target["doc_version"], review_level(doc, target), "review_diff")
    for shown in (opened, *(other for other_id, other in read.items() if other_id != doc_id)):
        audit_later(pool, trace_id, who.ctx.user_id, shown.detail(who.ctx, trace_id), who.ip, action="doc_view")

    return VersionDiffResponse(
        doc_id=doc_id,
        base=DiffVersionRef(version_id=base["version_id"], doc_version=base["doc_version"]) if base is not None else None,
        target=DiffVersionRef(version_id=target["version_id"], doc_version=target["doc_version"]),
        frontmatter=frontmatter,
        hunks=diff.hunks,
        is_coarse=diff.is_coarse,
        findings=findings,
        conflicts=conflicts,
        trace_id=trace_id,
    )
