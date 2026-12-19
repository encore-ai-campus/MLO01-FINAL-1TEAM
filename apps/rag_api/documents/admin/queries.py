"""문서 관리 조회 3종(목록 · 상세 · 변경점, documents_admin.md §3)."""
from collections import defaultdict
from datetime import date, datetime
from uuid import UUID

from rag_api.auth.context import AuthContext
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
    SupersededRejection,
    VersionDiffResponse,
    VersionRejection,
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
    _own_depts,
    _review_access,
    _review_version_changed,
    _to_kst,
    build_document,
    can_view_rejection,
    diff_markdown,
    scope_predicate,
    valid_pending_doc_type,
)
from rag_api.documents.service import HEAD_CHARS, audit_later, denial_detail, not_found
from rag_api.shared.config import Config
from rag_shared import audit
from rag_shared.current_version import today_kst
from rag_shared.source_check import SECURITY_LEVELS
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import DocumentWorkflowPolicy, evaluate_review, startup_workflow_policy


async def list_documents(
    pool,
    query: DocumentListQuery,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    today: date | None = None,
    policy: DocumentWorkflowPolicy | None = None,
) -> AdminDocumentListResponse:
    """3.1 문서 관리 목록. 업무 팩으로 거르지 않음."""
    pol = policy if policy is not None else startup_workflow_policy()
    if ctx.role not in ("ADMIN", "DEPT_MANAGER") and query.view != "review":
        raise ApiError(403, "ROLE_REQUIRED", "지정 검수자는 검수 대기 목록(view=review)만 조회할 수 있습니다.")
    day = today or today_kst()
    scope = scope_predicate(
        ctx,
        policy=pol,
        include_designated=(query.view == "review"),
        require_pending_for_designated=True,
        exclude_outside_grade_a=True,
    )
    extra = Sql("")
    if ctx.role == "ADMIN" and query.dept_owner is not None:
        extra += Sql(" AND d.dept_owner = $?", (query.dept_owner,))
    if query.q:
        pattern = f"%{_escape_like(query.q)}%"
        extra += Sql(r" AND (d.title ILIKE $? ESCAPE '\' OR d.doc_id ILIKE $? ESCAPE '\')", (pattern, pattern))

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

        built = [(r, build_document(r, by_doc[r["doc_id"]], day, cfg, ctx=ctx, policy=pol)) for r in doc_rows]

        if query.view == "draft":
            drafts = [(r, d) for r, d in built if d.state == "draft"]
            visible_ids = [r["doc_id"] for r, _ in drafts if can_view_rejection(ctx, r["allowed_depts"])]
            rejections = await audit.latest_doc_rejections(conn, visible_ids)
            items: list[tuple[datetime | None, str, AdminDraftDocument]] = []
            for r, d in drafts:
                rej = rejections.get(d.doc_id) if can_view_rejection(ctx, r["allowed_depts"]) else None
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
        # 대기 판이 검수 화면 권한(_review_access)에 막히는 문서는 검수 목록에서 뺌(다른 view 는 보이고 버튼만 false)
        docs = [d for r, d in built
                if d.pending is not None and not _review_access(ctx, r, _find_pending(by_doc[r["doc_id"]])).blocked]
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


async def get_document(
    pool,
    doc_id: str,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None = None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy | None = None,
) -> AdminDocumentDetailResponse:
    """3.2 문서 상세(모든 판 · 청크 존재 여부 · 반려 이력 · 진행 중인 복원 작업)."""
    pol = policy if policy is not None else startup_workflow_policy()
    day = today or today_kst()
    scope = scope_predicate(
        ctx,
        policy=pol,
        include_designated=True,
        require_pending_for_designated=True,
        exclude_outside_grade_a=False,
    )
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
        doc = await conn.fetchrow(sql, *args)
        if doc is None:
            raise not_found()

        outside_grade_a = doc["security_level"] == "A" and not (_own_depts(ctx) & set(doc["allowed_depts"]))
        is_own_dept_manager = ctx.role == "DEPT_MANAGER" and doc["dept_owner"] == ctx.dept_code
        if outside_grade_a and ctx.role != "ADMIN" and not is_own_dept_manager:
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "review", "grade_a_denied", trace_id), ip)
            raise not_found()

        v_sql, v_args = render(DETAIL_VERSIONS_SQL, scope=scope, doc_id=doc_id, head=HEAD_CHARS)
        ver_rows = await conn.fetch(v_sql, *v_args)

        show_rej = (ctx.role == "ADMIN" or is_own_dept_manager) and can_view_rejection(ctx, doc["allowed_depts"])
        rej_map = (
            await audit.version_rejections(conn, doc_id)
            if show_rej and any(v["version_status"] == "rejected" for v in ver_rows)
            else {}
        )
        job_row = await conn.fetchrow(RESTORE_JOB_SQL, doc_id)
        job_audit = (
            await audit.get_restore_request_audit(conn, job_row["job_id"])
            if job_row is not None and ctx.role != "ADMIN" and not is_own_dept_manager
            else None
        )

    summary = build_document(doc, ver_rows, day, cfg, ctx=ctx, policy=pol)
    if job_row is not None and ctx.role != "ADMIN" and not is_own_dept_manager:
        can_approve_doc = evaluate_review(
            pol, ctx, doc_dept_owner=doc["dept_owner"], doc_type=doc["doc_type"], uploaded_by=None, action="approve"
        ).allowed
        if not can_approve_doc or job_audit is None or job_audit["kind"] != "approve":
            job_row = None
    versions: list[AdminVersionItem] = []
    for v in ver_rows:
        rej_obj: VersionRejection | SupersededRejection | None = None
        if v["version_status"] == "rejected" and show_rej:
            info = rej_map.get(str(v["version_id"]))
            if info is not None:
                rej_obj = VersionRejection(
                    reason=info["reason"],
                    rejected_by=info["rejected_by"],
                    rejected_at=_to_kst(info["rejected_at"]),
                )
            else:
                rej_obj = SupersededRejection()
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
    return AdminDocumentDetailResponse(**summary.model_dump(), versions=versions, restore_job=restore_job, trace_id=trace_id)


async def get_version_diff(
    pool,
    doc_id: str,
    version_id: UUID,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
    policy: DocumentWorkflowPolicy | None = None,
) -> VersionDiffResponse:
    """3.3 검수 대기 판 변경점. A급 규칙(ADMIN 소속 밖 → doc_view 비동기, 비-ADMIN → 404 + acl_denied)."""
    pol = policy if policy is not None else startup_workflow_policy()
    day = today or today_kst()
    scope = scope_predicate(
        ctx,
        policy=pol,
        include_designated=True,
        require_pending_for_designated=True,
        exclude_outside_grade_a=False,
    )
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
        doc = await conn.fetchrow(sql, *args)
        if doc is None:
            raise not_found()

        t_sql, t_args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=version_id, head=HEAD_CHARS)
        target = await conn.fetchrow(t_sql, *t_args)
        if target is None:
            raise not_found()

        access = _review_access(ctx, doc, target)
        if access.blocked:
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "review", access.reason, trace_id), ip)
            raise not_found()

        if target["version_status"] != "pending_review":
            raise _review_version_changed(target["version_status"])

        target_meta, target_body = split_header(target["raw_markdown"])
        pending_doc_type = valid_pending_doc_type(target_meta)
        view_decision = evaluate_review(
            pol,
            ctx,
            doc_dept_owner=doc["dept_owner"],
            doc_type=doc["doc_type"],
            pending_doc_type=pending_doc_type,
            uploaded_by=target["uploaded_by"],
            action="view",
        )
        if not view_decision.allowed:
            raise ApiError(403, view_decision.error_code, view_decision.message)

        base = None
        if doc["current_version_id"] is not None:
            b_sql, b_args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=doc["current_version_id"],
                                   head=HEAD_CHARS)
            cand = await conn.fetchrow(b_sql, *b_args)
            if cand is not None and _is_current_version(doc, cand, day):
                base = cand

    base_body = split_header(base["raw_markdown"])[1] if base is not None else None
    hunks = diff_markdown(base_body, target_body)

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

    if access.reason is not None:  # 소속 밖 A급(머리말을 못 읽은 판 포함)을 통과한 ADMIN
        # 22차 1-1: 변경점 A급 열람 doc_view 는 응답 밖에서 쓰며, 실패해도 200 유지 + 운영 로그 기록
        audit_later(
            pool,
            trace_id,
            ctx.user_id,
            {
                "doc_id": doc_id,
                "version_id": str(target["version_id"]),
                "doc_version": target["doc_version"],
                "security_level": "A",
                "via": "review_diff",
                "trace_id": trace_id,
            },
            ip,
            action="doc_view",
        )

    return VersionDiffResponse(
        doc_id=doc_id,
        base=DiffVersionRef(version_id=base["version_id"], doc_version=base["doc_version"]) if base is not None else None,
        target=DiffVersionRef(version_id=target["version_id"], doc_version=target["doc_version"]),
        frontmatter=frontmatter,
        hunks=hunks,
        trace_id=trace_id,
    )
