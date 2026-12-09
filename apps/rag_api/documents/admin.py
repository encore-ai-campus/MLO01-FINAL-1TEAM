"""문서 관리 API 비즈니스 로직(documents_admin.md §2~§7, 계획 §4 PR 5 · PR 6).

조회 3개(목록 · 상세 · 변경점), 서버가 바로 바꾸는 9개(반려 · 버림 · 급히 내리기 · 연장 · 종료 · 담당자 확인 ·
열람 값 변경 · 열람 값 되돌리기 · 존재 공개 표시), 파이프라인 복원 작업 4개(승인 · 되돌리기 · 되살리기 · 복원 결과)를 담당합니다.
문서 · 청크를 읽는 모든 SQL 은 `{scope}`(ADMIN=TRUE, DEPT_MANAGER=`d.dept_owner = $?`)를 쓰며,
감사 로그 읽기 · 쓰기는 `rag_shared.audit` 으로만 접근합니다.
"""
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, add_months
from rag_api.contracts.documents_admin import (
    AclRollbackRequest,
    AclUpdateRequest,
    AdminDocument,
    AdminDocumentAclResponse,
    AdminDocumentDetailResponse,
    AdminDocumentListResponse,
    AdminDocumentResponse,
    AdminDraftDocument,
    AdminVersionItem,
    CurrentVersionSummary,
    DiffFrontmatter,
    DiffHunk,
    DiffVersionRef,
    DiscoverableRequest,
    DocumentFlags,
    DocumentListQuery,
    ExtendRequest,
    LastRejection,
    OptionalReasonRequest,
    PendingVersionSummary,
    ReactivateVersionRequest,
    RejectVersionRequest,
    RestoreJobAcceptedResponse,
    RestoreJobStatusResponse,
    RestoreJobSummary,
    RollbackVersionRequest,
    SupersededRejection,
    UnpublishRequest,
    VersionDiffResponse,
    VersionRejection,
)
from rag_api.documents.service import HEAD_CHARS, audit_later, denial_detail, not_found
from rag_api.knowledge_engine.acl import visible_set
from rag_api.settings import departments as dept_store
from rag_api.shared.config import Config
from rag_shared import audit
from rag_shared.cleanse import reason_pii
from rag_shared.current_version import KST, today_kst
from rag_shared.source_check import SECURITY_LEVELS, WHOLE
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header

_CLASSIFY_REASONS = ("low_confidence", "sensitive_dept")
_ACL_KEYS = frozenset({"security_level", "allowed_depts", "is_discoverable", "dept_owner"})

LIST_DOCS_SQL = """
SELECT d.doc_id, d.title, d.doc_type, d.dept_owner, d.security_level, d.allowed_depts,
       d.is_discoverable, d.review_reason, d.is_admin_review_needed, d.last_verified_at,
       d.current_version_id, d.is_abandoned, d.abandoned_at, d.updated_at
FROM document d
WHERE {scope}{extra}
ORDER BY d.doc_id ASC
"""

VERSIONS_FOR_DOCS_SQL = """
SELECT v.version_id, v.doc_id, v.doc_version, v.version_status, v.effective_from,
       v.effective_to, v.created_at, v.pii_purged_at, left(v.raw_markdown, {head}) AS head
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = ANY({doc_ids}::text[])
ORDER BY public.fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
"""

GET_DOC_SQL = """
SELECT d.doc_id, d.title, d.doc_type, d.dept_owner, d.security_level, d.allowed_depts,
       d.is_discoverable, d.review_reason, d.is_admin_review_needed, d.last_verified_at,
       d.current_version_id, d.is_abandoned, d.abandoned_at, d.updated_at
FROM document d
WHERE {scope} AND d.doc_id = {doc_id}
"""

LOCK_DOC_SQL = """
SELECT d.doc_id, d.title, d.doc_type, d.dept_owner, d.security_level, d.allowed_depts,
       d.is_discoverable, d.review_reason, d.is_admin_review_needed, d.last_verified_at,
       d.current_version_id, d.is_abandoned, d.abandoned_at, d.updated_at
FROM document d
WHERE {scope} AND d.doc_id = {doc_id}
FOR UPDATE
"""

DETAIL_VERSIONS_SQL = """
SELECT v.version_id, v.doc_id, v.doc_version, v.version_status, v.effective_from,
       v.effective_to, v.created_at, v.pii_purged_at, left(v.raw_markdown, {head}) AS head,
       (EXISTS (SELECT 1 FROM chunk c WHERE c.version_id = v.version_id AND c.doc_id = d.doc_id)
        OR EXISTS (SELECT 1 FROM chunk_history ch WHERE ch.version_id = v.version_id AND ch.doc_id = d.doc_id)
       ) AS has_chunks
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = {doc_id}
ORDER BY public.fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
"""

DOC_VERSIONS_SQL = """
SELECT v.version_id, v.doc_id, v.doc_version, v.version_status, v.effective_from,
       v.effective_to, v.created_at, v.pii_purged_at, left(v.raw_markdown, {head}) AS head,
       v.content_hash, public.fn_parse_doc_version_key(v.doc_version) AS version_key
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = {doc_id}
ORDER BY public.fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
"""

DIFF_VERSION_SQL = """
SELECT v.version_id, v.doc_id, v.doc_version, v.version_status, v.effective_from,
       v.effective_to, v.created_at, v.content_hash, v.raw_markdown
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = {doc_id} AND v.version_id = {version_id}
"""

RESTORE_JOB_SQL = """
SELECT job_id, job_status
FROM pipeline_job
WHERE doc_id = $1 AND job_type = 'restore' AND job_status IN ('pending', 'processing')
ORDER BY created_at DESC
LIMIT 1
"""

ENQUEUE_RESTORE_JOB_SQL = """
INSERT INTO pipeline_job (job_type, job_status, doc_lineage_key, doc_id, target_version_id, restore_payload, trace_id)
VALUES ('restore', 'pending', $1, $1, $2, $3::jsonb, $4)
ON CONFLICT (doc_id, target_version_id) WHERE job_type = 'restore' DO NOTHING
RETURNING job_id
"""

EXISTING_RESTORE_JOB_SQL = """
SELECT job_id
FROM pipeline_job
WHERE doc_id = $1 AND target_version_id = $2 AND job_type = 'restore'
LIMIT 1
"""

GET_ACTIVE_RESTORE_JOB_SQL = """
SELECT j.job_id, j.job_status, j.doc_id, j.target_version_id, j.created_at
FROM pipeline_job j
JOIN document d ON d.doc_id = j.doc_id
WHERE {scope} AND j.job_id = {job_id} AND j.job_type = 'restore'
"""

GET_FINISHED_RESTORE_JOB_SQL = """
SELECT r.job_id, r.doc_lineage_key AS doc_id, r.outcome, r.result_code, r.version_id, r.finished_at
FROM pipeline_job_result r
JOIN document d ON d.doc_id = r.doc_lineage_key
WHERE {scope} AND r.job_id = {job_id} AND r.job_type = 'restore'
"""


# --- 공용 판정 · 조립 ------------------------------------------------------------------------------------------


def scope_predicate(ctx: AuthContext, d: str = "d") -> Sql:
    """관리 권한 범위 조각(`{scope}`): ADMIN 은 전체, DEPT_MANAGER 는 소관 부서(겸직 제외)."""
    if ctx.role == "ADMIN":
        return Sql("TRUE")
    if ctx.role == "DEPT_MANAGER" and ctx.dept_code:
        return Sql(f"{d}.dept_owner = $?", (ctx.dept_code,))
    return Sql("FALSE")


def _to_kst(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _iso_kst(dt: datetime | None) -> str | None:
    kst = _to_kst(dt)
    return kst.isoformat() if kst is not None else None


def _iso_date(d: date | None) -> str | None:
    return d.isoformat() if d is not None else None


def _meta_date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _own_depts(ctx: AuthContext) -> set[str]:
    return {d for d in (ctx.dept_code, *ctx.extra_depts) if d}


def can_view_rejection(ctx: AuthContext, allowed_depts: Sequence[str]) -> bool:
    """반려 이력 공개 범위(22차 3-1): ADMIN 은 전 문서, DEPT_MANAGER 는 열람 집합 교집합."""
    depts = visible_set(ctx)
    if depts is None:
        return True
    return bool(set(depts) & set(allowed_depts))


def _is_current_version(doc_row: Mapping[str, Any], ver: Mapping[str, Any], today: date) -> bool:
    return (
        doc_row["current_version_id"] is not None
        and ver["version_id"] == doc_row["current_version_id"]
        and ver["version_status"] == "active"
        and (ver["effective_to"] is None or ver["effective_to"] >= today)
    )


def _find_current(doc_row: Mapping[str, Any], versions: Sequence[Mapping[str, Any]], today: date) -> Mapping[str, Any] | None:
    for v in versions:
        if _is_current_version(doc_row, v, today):
            return v
    return None


def _find_pending(versions: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for v in versions:
        if v["version_status"] == "pending_review":
            return v
    return None


def _classify_reason(meta: Mapping[str, Any], fallback_reason: str | None) -> str | None:
    reason = meta.get("review_reason")
    if reason in _CLASSIFY_REASONS:
        return reason
    return fallback_reason if fallback_reason in _CLASSIFY_REASONS else None


def _pending_reason_from_header(ver: Mapping[str, Any], fallback_reason: str | None) -> str | None:
    return _classify_reason(split_header(ver["head"])[0], fallback_reason)


def build_document(doc_row: Mapping[str, Any], versions: Sequence[Mapping[str, Any]], today: date, cfg: Config) -> AdminDocument:
    """문서 행 + 판 목록 → 명세 §2 공통 문서 모양."""
    current_row = _find_current(doc_row, versions, today)
    pending_row = _find_pending(versions)

    current = (
        CurrentVersionSummary(
            version_id=current_row["version_id"],
            doc_version=current_row["doc_version"],
            effective_from=current_row["effective_from"],
            effective_to=current_row["effective_to"],
        )
        if current_row is not None
        else None
    )

    pending = None
    if pending_row is not None:
        p_meta = split_header(pending_row["head"])[0]
        rec_owner = p_meta.get("dept_owner")
        if not isinstance(rec_owner, str) or not rec_owner.strip():
            rec_owner = doc_row["dept_owner"]
        pending = PendingVersionSummary(
            version_id=pending_row["version_id"],
            doc_version=pending_row["doc_version"],
            review_reason=_classify_reason(p_meta, doc_row["review_reason"]),
            recommended_dept_owner=rec_owner,
            effective_from=pending_row["effective_from"],
            uploaded_at=_to_kst(pending_row["created_at"]),
        )

    has_archived_or_expired = any(
        v["version_status"] == "archived"
        or (v["version_status"] == "active" and v["effective_to"] is not None and v["effective_to"] < today)
        for v in versions
    )
    if current_row is not None:
        state = "published"
    elif doc_row["is_abandoned"]:
        state = "abandoned"
    elif has_archived_or_expired:
        state = "unpublished"
    elif pending_row is not None:
        state = "review_new"
    elif versions and all(v["version_status"] == "rejected" for v in versions):
        state = "draft"
    else:
        state = "unpublished"

    verify_due_on: date | None = None
    expiring = False
    unverified = False
    if current_row is not None:
        basis_dt = max(
            t for t in (_to_kst(doc_row["last_verified_at"]), _to_kst(current_row["created_at"])) if t is not None
        )
        chapter = split_header(current_row["head"])[0].get("chapter_id")
        long_interval = doc_row["doc_type"] == "official_policy" and chapter in cfg.long_interval_chapters
        months = cfg.verify_long_interval_months if long_interval else cfg.verify_interval_months
        verify_due_on = add_months(basis_dt.date(), months)
        unverified = verify_due_on < today
        expiring = (
            current_row["effective_to"] is not None
            and current_row["effective_to"] <= today + timedelta(days=cfg.expiry_notice_days)
        )

    return AdminDocument(
        doc_id=doc_row["doc_id"],
        title=doc_row["title"],
        doc_type=doc_row["doc_type"],
        dept_owner=doc_row["dept_owner"],
        security_level=doc_row["security_level"],
        allowed_depts=list(doc_row["allowed_depts"]),
        is_discoverable=doc_row["is_discoverable"],
        state=state,
        current=current,
        pending=pending,
        review_reason=doc_row["review_reason"],
        last_verified_at=_to_kst(doc_row["last_verified_at"]),
        verify_due_on=verify_due_on,
        flags=DocumentFlags(expiring=expiring, unverified=unverified),
        abandoned_at=_to_kst(doc_row["abandoned_at"]),
        updated_at=_to_kst(doc_row["updated_at"]),
    )


def check_reason(reason: str | None) -> tuple[str | None, list[str]]:
    """사유 개인정보 두 단계(documents_admin.md §8, rag_shared.cleanse.reason_pii)."""
    if reason is None:
        return None, []
    masked, blocked, warn = reason_pii(reason)
    if blocked:
        raise ApiError(
            400,
            "VALIDATION_FAILED",
            "사유에 주민·외국인등록·여권·운전면허·카드·계좌번호가 있습니다.",
            {"issues": [f"DATA:PII_IN_REASON:{kind}" for kind in blocked]},
        )
    return masked, (["WARN:PII_IN_REASON"] if warn else [])


def diff_markdown(base_body: str | None, target_body: str) -> list[DiffHunk]:
    """줄 단위 변경점 계산(3.3). 현행이 없으면 새 문서이므로 insert 한 덩어리."""
    if base_body is None:
        return [DiffHunk(op="insert", text=target_body)]
    a = base_body.splitlines(keepends=True)
    b = target_body.splitlines(keepends=True)
    hunks: list[DiffHunk] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if tag == "equal":
            hunks.append(DiffHunk(op="equal", text="".join(a[i1:i2])))
        elif tag == "delete":
            hunks.append(DiffHunk(op="delete", text="".join(a[i1:i2])))
        elif tag == "insert":
            hunks.append(DiffHunk(op="insert", text="".join(b[j1:j2])))
        elif tag == "replace":
            hunks.append(DiffHunk(op="delete", text="".join(a[i1:i2])))
            hunks.append(DiffHunk(op="insert", text="".join(b[j1:j2])))
    return hunks


def _conflict(reason: str, message: str) -> ApiError:
    return ApiError(409, "CONFLICT", message, {"detail": {"reason": reason}})


def _review_version_changed(version_status: str) -> ApiError:
    return ApiError(
        409,
        "REVIEW_VERSION_CHANGED",
        "검수 대기 상태가 바뀐 판입니다.",
        {"detail": {"version_status": version_status}},
    )


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _validate_grade_depts(level: Any, allowed_depts: Any) -> tuple[str | None, list[str] | None]:
    """(오류 필드, 중복 제거된 allowed_depts). 오류가 없으면 오류 필드가 None."""
    if level not in SECURITY_LEVELS:
        return "security_level", None
    if not isinstance(allowed_depts, list) or not allowed_depts or not all(isinstance(d, str) and d for d in allowed_depts):
        return "allowed_depts", None
    deduped = list(dict.fromkeys(allowed_depts))
    if level == "D":
        return (None, deduped) if deduped == ["PUBLIC"] else ("allowed_depts", None)
    if level == "C":
        return (None, deduped) if deduped == ["ALL_EMP"] else ("allowed_depts", None)
    if any(d in WHOLE for d in deduped):
        return "allowed_depts", None
    return None, deduped


async def _fetch_doc_and_versions(conn, ctx: AuthContext, doc_id: str, *, lock: bool = False):
    scope = scope_predicate(ctx)
    sql, args = render(LOCK_DOC_SQL if lock else GET_DOC_SQL, scope=scope, doc_id=doc_id)
    doc = await conn.fetchrow(sql, *args)
    if doc is None:
        raise not_found()
    v_sql, v_args = render(DOC_VERSIONS_SQL, scope=scope, doc_id=doc_id, head=HEAD_CHARS)
    versions = await conn.fetch(v_sql, *v_args)
    return doc, versions


async def _has_pending_quarterly_task(conn, doc_id: str) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT EXISTS ("
            " SELECT 1 FROM review_task"
            " WHERE task_type = 'quarterly_overdue' AND target_type = 'document'"
            "   AND target_id = $1 AND status = 'pending'"
            ")",
            doc_id,
        )
    )


# --- B. 조회 (3.1 · 3.2 · 3.3) ---------------------------------------------------------------------------------


async def list_documents(
    pool,
    query: DocumentListQuery,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    today: date | None = None,
) -> AdminDocumentListResponse:
    """3.1 문서 관리 목록. 업무 팩으로 거르지 않음."""
    day = today or today_kst()
    scope = scope_predicate(ctx)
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

        built = [(r, build_document(r, by_doc[r["doc_id"]], day, cfg)) for r in doc_rows]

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
        docs = [d for d in docs if d.pending is not None]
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
    today: date | None = None,
) -> AdminDocumentDetailResponse:
    """3.2 문서 상세(모든 판 · 청크 존재 여부 · 반려 이력 · 진행 중인 복원 작업)."""
    day = today or today_kst()
    scope = scope_predicate(ctx)
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
        doc = await conn.fetchrow(sql, *args)
        if doc is None:
            raise not_found()

        v_sql, v_args = render(DETAIL_VERSIONS_SQL, scope=scope, doc_id=doc_id, head=HEAD_CHARS)
        ver_rows = await conn.fetch(v_sql, *v_args)

        show_rej = can_view_rejection(ctx, doc["allowed_depts"])
        rej_map = (
            await audit.version_rejections(conn, doc_id)
            if show_rej and any(v["version_status"] == "rejected" for v in ver_rows)
            else {}
        )
        job_row = await conn.fetchrow(RESTORE_JOB_SQL, doc_id)

    summary = build_document(doc, ver_rows, day, cfg)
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
) -> VersionDiffResponse:
    """3.3 검수 대기 판 변경점. A급 규칙(ADMIN 소속 밖 → doc_view 비동기, DEPT_MANAGER → 404 + acl_denied)."""
    day = today or today_kst()
    scope = scope_predicate(ctx)
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        sql, args = render(GET_DOC_SQL, scope=scope, doc_id=doc_id)
        doc = await conn.fetchrow(sql, *args)
        if doc is None:
            raise not_found()

        t_sql, t_args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=version_id)
        target = await conn.fetchrow(t_sql, *t_args)
        if target is None:
            raise not_found()

        own = _own_depts(ctx)
        outside_grade_a = doc["security_level"] == "A" and not (own & set(doc["allowed_depts"]))
        if outside_grade_a and ctx.role == "DEPT_MANAGER":
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "review", "grade_a_denied", trace_id), ip)
            raise not_found()

        if target["version_status"] != "pending_review":
            raise _review_version_changed(target["version_status"])

        base = None
        if doc["current_version_id"] is not None:
            b_sql, b_args = render(DIFF_VERSION_SQL, scope=scope, doc_id=doc_id, version_id=doc["current_version_id"])
            cand = await conn.fetchrow(b_sql, *b_args)
            if cand is not None and _is_current_version(doc, cand, day):
                base = cand

    target_meta, target_body = split_header(target["raw_markdown"])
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

    if outside_grade_a and ctx.role == "ADMIN":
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


# --- C. 서버가 바로 바꾸는 9개 ---------------------------------------------------------------------------------


async def reject_version(
    pool,
    doc_id: str,
    version_id: UUID,
    body: RejectVersionRequest,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentResponse:
    """4.2 검수 대기 판 반려."""
    masked_reason, warnings = check_reason(body.reason)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        target = next((v for v in versions if v["version_id"] == version_id), None)
        if target is None:
            raise not_found()

        if doc["security_level"] == "A" and ctx.role == "DEPT_MANAGER" and not (_own_depts(ctx) & set(doc["allowed_depts"])):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "review", "grade_a_denied", trace_id), ip)
            raise not_found()

        if target["version_status"] != "pending_review":
            raise _review_version_changed(target["version_status"])

        await conn.execute(
            "UPDATE document_version SET version_status = 'rejected' WHERE version_id = $1 AND doc_id = $2",
            version_id,
            doc_id,
        )
        await conn.execute(
            "UPDATE review_task SET status = 'rejected', decided_by = $2, decision_note = $3, decided_at = NOW()"
            " WHERE task_type = 'doc_classify' AND status = 'pending'"
            "   AND ((target_type = 'document_version' AND target_id = $1)"
            "        OR (target_type = 'document' AND target_id = $4))",
            str(version_id),
            ctx.user_id,
            masked_reason,
            doc_id,
        )

        other_pending = next((v for v in versions if v["version_id"] != version_id and v["version_status"] == "pending_review"), None)
        if other_pending is not None:
            new_reason = _pending_reason_from_header(other_pending, doc["review_reason"])
        elif await _has_pending_quarterly_task(conn, doc_id) or (
            doc["is_admin_review_needed"] and doc["review_reason"] == "quarterly_overdue"
        ):
            new_reason = "quarterly_overdue"
        else:
            new_reason = None

        await conn.execute(
            "UPDATE document SET is_admin_review_needed = $2, review_reason = $3 WHERE doc_id = $1",
            doc_id,
            new_reason is not None,
            new_reason,
        )
        await audit.record(
            conn,
            "doc_reject",
            ctx.user_id,
            None,
            {
                "doc_id": doc_id,
                "version_id": str(target["version_id"]),
                "doc_version": target["doc_version"],
                "content_hash": target["content_hash"],
                "before": {"version_status": "pending_review"},
                "after": {"version_status": "rejected"},
                "reason": masked_reason,
                "trace_id": trace_id,
            },
            ip,
        )
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id)

    summary = build_document(updated_doc, updated_versions, day, cfg)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def abandon_document(
    pool,
    doc_id: str,
    body: OptionalReasonRequest,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentResponse:
    """4.3 반려된 새 문서(`state == 'draft'`) 버림. 이미 버린 문서 포함 그 밖은 409 NOT_DRAFT."""
    masked_reason, warnings = check_reason(body.reason)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        current_view = build_document(doc, versions, day, cfg)
        if current_view.state != "draft":
            raise _conflict("NOT_DRAFT", "다듬는 중(draft) 상태의 문서만 버릴 수 있습니다.")

        await conn.execute("UPDATE document SET is_abandoned = TRUE, abandoned_at = NOW() WHERE doc_id = $1", doc_id)
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "before": {"is_abandoned": False},
            "after": {"is_abandoned": True},
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        await audit.record(conn, "doc_abandon", ctx.user_id, None, detail, ip)
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id)

    summary = build_document(updated_doc, updated_versions, day, cfg)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def unpublish_document(
    pool,
    doc_id: str,
    body: UnpublishRequest,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentResponse:
    """5.1 급히 내리기. 현행 판을 archived · 종료일=오늘, 포인터 NULL(검수 대기 판·표시 유지)."""
    masked_reason, warnings = check_reason(body.reason)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        cur = _find_current(doc, versions, day)
        if cur is None:
            raise _conflict("NO_CURRENT", "내릴 현행 판이 없습니다.")

        await conn.execute(
            "UPDATE document_version SET version_status = 'archived', effective_to = $2 WHERE version_id = $1 AND doc_id = $3",
            cur["version_id"],
            day,
            doc_id,
        )
        await conn.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = $1", doc_id)
        await audit.record(
            conn,
            "doc_unpublish",
            ctx.user_id,
            None,
            {
                "doc_id": doc_id,
                "version_id": str(cur["version_id"]),
                "doc_version": cur["doc_version"],
                "before": {
                    "version_status": cur["version_status"],
                    "effective_to": _iso_date(cur["effective_to"]),
                    "current_version_id": str(cur["version_id"]),
                },
                "after": {
                    "version_status": "archived",
                    "effective_to": day.isoformat(),
                    "current_version_id": None,
                },
                "reason": masked_reason,
                "trace_id": trace_id,
            },
            ip,
        )
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id)

    summary = build_document(updated_doc, updated_versions, day, cfg)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def extend_document(
    pool,
    doc_id: str,
    body: ExtendRequest,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentResponse:
    """5.2 현행 판 효력 종료일 연장(또는 종료일 없음). 바뀐 값이 없으면 200 · 감사 0건."""
    day = today or today_kst()
    if body.effective_to is not None and body.effective_to < day:
        raise ApiError(422, "VALIDATION_FAILED", "effective_to: 오늘 이후 날짜여야 합니다.", {"field": "effective_to"})
    masked_reason, warnings = check_reason(body.reason)

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        cur = _find_current(doc, versions, day)
        if cur is None:
            raise _conflict("NO_CURRENT", "연장할 현행 판이 없습니다.")

        if cur["effective_to"] == body.effective_to:
            summary = build_document(doc, versions, day, cfg)
            return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)

        await conn.execute(
            "UPDATE document_version SET effective_to = $2 WHERE version_id = $1 AND doc_id = $3",
            cur["version_id"],
            body.effective_to,
            doc_id,
        )
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "version_id": str(cur["version_id"]),
            "doc_version": cur["doc_version"],
            "before": {"effective_to": _iso_date(cur["effective_to"])},
            "after": {"effective_to": _iso_date(body.effective_to)},
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        await audit.record(conn, "doc_extend", ctx.user_id, None, detail, ip)
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id)

    summary = build_document(updated_doc, updated_versions, day, cfg)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def expire_document(
    pool,
    doc_id: str,
    body: OptionalReasonRequest,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentResponse:
    """5.3 현행 판 수동 종료(`effective_to = today`). 이미 오늘이면 200 · 감사 0건."""
    masked_reason, warnings = check_reason(body.reason)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        cur = _find_current(doc, versions, day)
        if cur is None:
            raise _conflict("NO_CURRENT", "종료할 현행 판이 없습니다.")

        if cur["effective_to"] == day:
            summary = build_document(doc, versions, day, cfg)
            return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)

        await conn.execute(
            "UPDATE document_version SET effective_to = $2 WHERE version_id = $1 AND doc_id = $3",
            cur["version_id"],
            day,
            doc_id,
        )
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "version_id": str(cur["version_id"]),
            "doc_version": cur["doc_version"],
            "before": {"effective_to": _iso_date(cur["effective_to"])},
            "after": {"effective_to": day.isoformat()},
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        await audit.record(conn, "doc_expire", ctx.user_id, None, detail, ip)
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id)

    summary = build_document(updated_doc, updated_versions, day, cfg)
    return AdminDocumentResponse(**summary.model_dump(), warnings=warnings, trace_id=trace_id)


async def verify_document(
    pool,
    doc_id: str,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentResponse:
    """5.4 담당자 확인. `last_verified_at = NOW()` + 열린 `quarterly_overdue` 검토 작업 닫기 + 검수 표시 재계산."""
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        cur = _find_current(doc, versions, day)
        if cur is None:
            raise _conflict("NO_CURRENT", "확인할 현행 판이 없습니다.")

        await conn.execute(
            "UPDATE review_task SET status = 'approved', decided_by = $2, decided_at = NOW()"
            " WHERE task_type = 'quarterly_overdue' AND target_type = 'document'"
            "   AND target_id = $1 AND status = 'pending'",
            doc_id,
            ctx.user_id,
        )

        pending_row = _find_pending(versions)
        new_reason = _pending_reason_from_header(pending_row, doc["review_reason"]) if pending_row is not None else None
        new_verified_at = await conn.fetchval(
            "UPDATE document SET last_verified_at = NOW(), is_admin_review_needed = $2, review_reason = $3"
            " WHERE doc_id = $1 RETURNING last_verified_at",
            doc_id,
            new_reason is not None,
            new_reason,
        )
        await audit.record(
            conn,
            "doc_verify",
            ctx.user_id,
            None,
            {
                "doc_id": doc_id,
                "version_id": str(cur["version_id"]),
                "doc_version": cur["doc_version"],
                "before": {"last_verified_at": _iso_kst(doc["last_verified_at"])},
                "after": {"last_verified_at": _iso_kst(new_verified_at)},
                "trace_id": trace_id,
            },
            ip,
        )
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id)

    summary = build_document(updated_doc, updated_versions, day, cfg)
    return AdminDocumentResponse(**summary.model_dump(), warnings=[], trace_id=trace_id)


async def _commit_acl_change(
    conn, doc: Mapping[str, Any], versions: Sequence[Mapping[str, Any]],
    new_level: str, new_depts: list[str], new_owner: str, new_disc: bool,
    *, action: str, ctx: AuthContext, cfg: Config, day: date,
    warnings: list[str], masked_reason: str | None, trace_id: str, ip: str | None,
    extra_detail: Mapping[str, Any] | None = None,
) -> AdminDocumentAclResponse:
    doc_id = doc["doc_id"]
    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    if new_level != doc["security_level"]:
        before["security_level"], after["security_level"] = doc["security_level"], new_level
    old_depts = list(doc["allowed_depts"])
    if set(new_depts) != set(old_depts) or len(new_depts) != len(old_depts):
        before["allowed_depts"], after["allowed_depts"] = old_depts, new_depts
    if new_owner != doc["dept_owner"]:
        before["dept_owner"], after["dept_owner"] = doc["dept_owner"], new_owner
    if new_disc != doc["is_discoverable"]:
        before["is_discoverable"], after["is_discoverable"] = doc["is_discoverable"], new_disc

    if not before:
        summary = build_document(doc, versions, day, cfg)
        return AdminDocumentAclResponse(**summary.model_dump(), warnings=warnings, audit_log_id=None, trace_id=trace_id)

    await conn.execute(
        "UPDATE document SET security_level = $2, allowed_depts = $3, dept_owner = $4, is_discoverable = $5"
        " WHERE doc_id = $1",
        doc_id, new_level, new_depts, new_owner, new_disc,
    )
    detail: dict[str, Any] = {"doc_id": doc_id, **(extra_detail or {}), "before": before, "after": after, "trace_id": trace_id}
    if masked_reason is not None:
        detail["reason"] = masked_reason
    log_id = await audit.record(conn, action, ctx.user_id, None, detail, ip)
    updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id)
    summary = build_document(updated_doc, updated_versions, day, cfg)
    return AdminDocumentAclResponse(**summary.model_dump(), warnings=warnings, audit_log_id=log_id, trace_id=trace_id)


async def update_acl(
    pool,
    doc_id: str,
    body: AclUpdateRequest,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentAclResponse:
    """7.1 열람 값 · 소관 부서 변경(ADMIN 전용). 등급이 B가 아니게 되면 is_discoverable=false."""
    if body.security_level is None and body.allowed_depts is None and body.dept_owner is None:
        raise ApiError(422, "VALIDATION_FAILED", "바꿀 열람 값이나 소관 부서를 하나 이상 보내세요.", {"field": "security_level"})
    if (body.security_level is None) != (body.allowed_depts is None):
        missing = "allowed_depts" if body.allowed_depts is None else "security_level"
        raise ApiError(422, "VALIDATION_FAILED", "security_level 과 allowed_depts 는 함께 보내야 합니다.", {"field": missing})

    deduped_allowed: list[str] | None = None
    if body.security_level is not None:
        bad_field, deduped_allowed = _validate_grade_depts(body.security_level, body.allowed_depts)
        if bad_field is not None:
            raise ApiError(422, "VALIDATION_FAILED", f"{bad_field}: 보안 등급과 열람 부서 짝이 맞지 않습니다.", {"field": bad_field})

    masked_reason, warnings = check_reason(body.reason)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)

        codes_to_check: list[str] = []
        if body.dept_owner is not None:
            codes_to_check.append(body.dept_owner)
        if deduped_allowed is not None and body.security_level in ("A", "B"):
            codes_to_check.extend(deduped_allowed)
        if codes_to_check:
            active = await dept_store.active_codes(conn, list(dict.fromkeys(codes_to_check)))
            if body.dept_owner is not None and body.dept_owner not in active:
                raise ApiError(422, "VALIDATION_FAILED", "dept_owner: 활성 부서 코드가 아닙니다.", {"field": "dept_owner"})
            if deduped_allowed is not None and body.security_level in ("A", "B") and any(d not in active for d in deduped_allowed):
                raise ApiError(422, "VALIDATION_FAILED", "allowed_depts: 활성 부서 코드만 넣을 수 있습니다.", {"field": "allowed_depts"})

        new_level = body.security_level if body.security_level is not None else doc["security_level"]
        new_depts = deduped_allowed if deduped_allowed is not None else list(doc["allowed_depts"])
        new_owner = body.dept_owner if body.dept_owner is not None else doc["dept_owner"]
        new_disc = False if new_level != "B" else doc["is_discoverable"]

        return await _commit_acl_change(
            conn, doc, versions, new_level, new_depts, new_owner, new_disc,
            action="doc_acl_update", ctx=ctx, cfg=cfg, day=day,
            warnings=warnings, masked_reason=masked_reason, trace_id=trace_id, ip=ip,
        )


async def rollback_acl(
    pool,
    doc_id: str,
    body: AclRollbackRequest,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentAclResponse:
    """7.2 열람 값 · 소관 부서 되돌리기(ADMIN 전용). 합친 값이 유효하지 않으면 409 ROLLBACK_INVALID."""
    masked_reason, warnings = check_reason(body.reason)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        entry = await audit.get_audit_log(conn, body.log_id)
        if entry is None:
            raise ApiError(404, "NOT_FOUND", "감사 기록을 찾을 수 없습니다.")

        entry_detail = entry["detail"]
        if not isinstance(entry_detail, dict):
            raise ApiError(422, "VALIDATION_FAILED", "log_id: 이 문서의 열람 값 변경 기록이 아닙니다.", {"field": "log_id"})
        entry_before = entry_detail.get("before")
        if (
            entry["action"] not in ("doc_acl_update", "doc_acl_rollback")
            or entry_detail.get("doc_id") != doc_id
            or not isinstance(entry_before, dict)
            or not entry_before
            or not (set(entry_before) <= _ACL_KEYS)
        ):
            raise ApiError(422, "VALIDATION_FAILED", "log_id: 이 문서의 열람 값 변경 기록이 아닙니다.", {"field": "log_id"})

        target_level = entry_before.get("security_level", doc["security_level"])
        target_depts_raw = entry_before.get("allowed_depts", list(doc["allowed_depts"]))
        target_owner = entry_before.get("dept_owner", doc["dept_owner"])
        if "is_discoverable" in entry_before:
            target_disc = entry_before["is_discoverable"]
        else:
            target_disc = False if target_level != "B" else doc["is_discoverable"]

        bad_field, target_depts = _validate_grade_depts(target_level, target_depts_raw)
        if (
            bad_field is not None
            or target_depts is None
            or not isinstance(target_owner, str)
            or not target_owner
            or not isinstance(target_disc, bool)
            or (target_disc and target_level != "B")
        ):
            raise _conflict("ROLLBACK_INVALID", "되돌릴 열람 값이 현재 문서 등급 규칙과 맞지 않습니다.")

        needed_depts = [target_owner, *(target_depts if target_level in ("A", "B") else ())]
        active = await dept_store.active_codes(conn, list(dict.fromkeys(needed_depts)))
        if any(code not in active for code in needed_depts):
            raise _conflict("ROLLBACK_INVALID", "되돌릴 부서 코드가 비활성 상태이거나 존재하지 않습니다.")

        return await _commit_acl_change(
            conn, doc, versions, target_level, target_depts, target_owner, target_disc,
            action="doc_acl_rollback", ctx=ctx, cfg=cfg, day=day,
            warnings=warnings, masked_reason=masked_reason, trace_id=trace_id, ip=ip,
            extra_detail={"log_id": str(body.log_id)},
        )


async def set_discoverable(
    pool,
    doc_id: str,
    body: DiscoverableRequest,
    ctx: AuthContext,
    cfg: Config,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> AdminDocumentResponse:
    """7.3 존재 공개 표시. B급 검사를 먼저(409 NOT_GRADE_B), 같은 값이면 200 · 감사 0건."""
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        if doc["security_level"] != "B":
            raise _conflict("NOT_GRADE_B", "B급 문서만 존재 공개 표시를 바꿀 수 있습니다.")

        if doc["is_discoverable"] == body.is_discoverable:
            summary = build_document(doc, versions, day, cfg)
            return AdminDocumentResponse(**summary.model_dump(), warnings=[], trace_id=trace_id)

        await conn.execute("UPDATE document SET is_discoverable = $2 WHERE doc_id = $1", doc_id, body.is_discoverable)
        await audit.record(
            conn,
            "doc_acl_update",
            ctx.user_id,
            None,
            {
                "doc_id": doc_id,
                "before": {"is_discoverable": doc["is_discoverable"]},
                "after": {"is_discoverable": body.is_discoverable},
                "trace_id": trace_id,
            },
            ip,
        )
        updated_doc, updated_versions = await _fetch_doc_and_versions(conn, ctx, doc_id)

    summary = build_document(updated_doc, updated_versions, day, cfg)
    return AdminDocumentResponse(**summary.model_dump(), warnings=[], trace_id=trace_id)


# --- D. 파이프라인 작업으로 넘기는 4개 (4.1 승인 · 6.1 되돌리기 · 6.2 되살리기 · 6.3 복원 결과) --------------


def _restore_before_snapshot(doc: Mapping[str, Any], db_cur: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        "current_version_id": str(doc["current_version_id"]) if doc["current_version_id"] is not None else None,
        "current_effective_to": _iso_date(db_cur["effective_to"]) if db_cur is not None else None,
        "security_level": doc["security_level"],
        "allowed_depts": list(doc["allowed_depts"]),
        "is_discoverable": doc["is_discoverable"],
        "dept_owner": doc["dept_owner"],
    }


def _restore_accepted(job_id: UUID, warnings: list[str], trace_id: str) -> RestoreJobAcceptedResponse:
    return RestoreJobAcceptedResponse(
        job_id=job_id,
        status_url=f"/admin/v1/documents/restore-jobs/{job_id}",
        warnings=warnings,
        trace_id=trace_id,
    )


async def _enqueue_restore_job(
    conn,
    *,
    doc_id: str,
    target_version_id: UUID,
    payload: dict[str, Any],
    trace_id: str,
    action: str,
    actor_user_id: UUID | None,
    audit_detail: dict[str, Any],
    ip: str | None,
) -> UUID:
    """복원 작업 적재 + 신규 적재 시에만 같은 트랜잭션에 감사 기록(중복 요청은 기존 job_id · 감사 0건)."""
    encoded = json.dumps(payload, ensure_ascii=False)
    for _ in range(2):
        job_id = await conn.fetchval(ENQUEUE_RESTORE_JOB_SQL, doc_id, target_version_id, encoded, trace_id)
        if job_id is not None:
            await audit.record(conn, action, actor_user_id, None, {**audit_detail, "job_id": str(job_id)}, ip)
            return job_id
        existing = await conn.fetchval(EXISTING_RESTORE_JOB_SQL, doc_id, target_version_id)
        if existing is not None:
            return existing
    raise _conflict("RESTORE_RACE", "진행 중인 복원 작업 상태를 확인하지 못했습니다.")


async def approve_version(
    pool,
    doc_id: str,
    version_id: UUID,
    body: OptionalReasonRequest,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None,
) -> RestoreJobAcceptedResponse:
    """4.1 검수 대기 판 승인(202). DB 원본 current_version_id · 소관 부서 · 열람 값을 작업에 담아 넘김."""
    masked_reason, warnings = check_reason(body.reason)

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        target = next((v for v in versions if v["version_id"] == version_id), None)
        if target is None:
            raise not_found()

        if doc["security_level"] == "A" and ctx.role == "DEPT_MANAGER" and not (_own_depts(ctx) & set(doc["allowed_depts"])):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "review", "grade_a_denied", trace_id), ip)
            raise not_found()

        if target["version_status"] != "pending_review":
            raise _review_version_changed(target["version_status"])

        db_cur = next((v for v in versions if v["version_id"] == doc["current_version_id"]), None)
        snapshot = _restore_before_snapshot(doc, db_cur)
        payload: dict[str, Any] = {
            "kind": "approve",
            "doc_id": doc_id,
            "version_id": str(target["version_id"]),
            **snapshot,
            "requested_by": str(ctx.user_id) if ctx.user_id is not None else None,
        }
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "version_id": str(target["version_id"]),
            "doc_version": target["doc_version"],
            "deferred": True,
            "before": snapshot,
            "after": None,
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        job_id = await _enqueue_restore_job(
            conn,
            doc_id=doc_id,
            target_version_id=target["version_id"],
            payload=payload,
            trace_id=trace_id,
            action="doc_approve",
            actor_user_id=ctx.user_id,
            audit_detail=detail,
            ip=ip,
        )

    return _restore_accepted(job_id, warnings, trace_id)


async def rollback_version(
    pool,
    doc_id: str,
    body: RollbackVersionRequest,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> RestoreJobAcceptedResponse:
    """6.1 직전 보관 판(N-1)으로 되돌리기(ADMIN 전용, 202). 소속 밖 A급은 404 + acl_denied(via=rollback)."""
    masked_reason, warnings = check_reason(body.reason)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        if doc["security_level"] == "A" and not (_own_depts(ctx) & set(doc["allowed_depts"])):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "rollback", "grade_a_denied", trace_id), ip)
            raise not_found()

        cur = _find_current(doc, versions, day)
        if cur is None or cur["version_id"] != body.current_version_id:
            raise _conflict("CURRENT_CHANGED", "현행 판이 화면에서 보던 판과 다릅니다.")

        previous = next(
            (v for v in versions if v["version_status"] == "archived" and v["version_key"] < cur["version_key"]),
            None,
        )
        if previous is None:
            raise _conflict("NO_PREVIOUS", "되돌릴 이전 보관 판이 없습니다.")
        if previous["pii_purged_at"] is not None:
            raise _conflict("PII_PURGED", "퇴사자 폐기로 치환된 판은 되돌릴 수 없습니다.")

        snapshot = _restore_before_snapshot(doc, cur)
        payload: dict[str, Any] = {
            "kind": "rollback",
            "doc_id": doc_id,
            "version_id": str(previous["version_id"]),
            **snapshot,
            "requested_by": str(ctx.user_id) if ctx.user_id is not None else None,
        }
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "version_id": str(previous["version_id"]),
            "doc_version": previous["doc_version"],
            "deferred": True,
            "before": snapshot,
            "after": None,
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        job_id = await _enqueue_restore_job(
            conn,
            doc_id=doc_id,
            target_version_id=previous["version_id"],
            payload=payload,
            trace_id=trace_id,
            action="doc_rollback",
            actor_user_id=ctx.user_id,
            audit_detail=detail,
            ip=ip,
        )

    return _restore_accepted(job_id, warnings, trace_id)


async def reactivate_version(
    pool,
    doc_id: str,
    body: ReactivateVersionRequest,
    ctx: AuthContext,
    trace_id: str,
    *,
    ip: str | None,
    today: date | None = None,
) -> RestoreJobAcceptedResponse:
    """6.2 보관 판 되살리기(ADMIN 전용, 202). 소속 밖 A급은 404 + acl_denied(via=reactivate)."""
    day = today or today_kst()
    if body.effective_to is not None and body.effective_to < day:
        raise ApiError(422, "VALIDATION_FAILED", "effective_to: 오늘 이후 날짜여야 합니다.", {"field": "effective_to"})
    masked_reason, warnings = check_reason(body.reason)

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_doc_and_versions(conn, ctx, doc_id, lock=True)
        if doc["security_level"] == "A" and not (_own_depts(ctx) & set(doc["allowed_depts"])):
            audit_later(pool, trace_id, ctx.user_id, denial_detail(ctx, doc_id, "reactivate", "grade_a_denied", trace_id), ip)
            raise not_found()

        target = next((v for v in versions if v["version_id"] == body.version_id), None)
        if target is None:
            raise not_found()

        if any(v["version_status"] == "active" for v in versions):
            raise _conflict("HAS_ACTIVE", "활성 판이 있는 문서는 되살릴 수 없습니다.")
        if target["version_status"] != "archived":
            raise _conflict("NOT_ARCHIVED", "보관(archived) 상태의 판만 되살릴 수 있습니다.")
        if target["pii_purged_at"] is not None:
            raise _conflict("PII_PURGED", "퇴사자 폐기로 치환된 판은 되살릴 수 없습니다.")

        db_cur = next((v for v in versions if v["version_id"] == doc["current_version_id"]), None)
        snapshot = _restore_before_snapshot(doc, db_cur)
        payload: dict[str, Any] = {
            "kind": "reactivate",
            "doc_id": doc_id,
            "version_id": str(target["version_id"]),
            **snapshot,
            "effective_to": _iso_date(body.effective_to),
            "requested_by": str(ctx.user_id) if ctx.user_id is not None else None,
        }
        detail: dict[str, Any] = {
            "doc_id": doc_id,
            "version_id": str(target["version_id"]),
            "doc_version": target["doc_version"],
            "deferred": True,
            "effective_to": _iso_date(body.effective_to),
            "before": snapshot,
            "after": None,
            "trace_id": trace_id,
        }
        if masked_reason is not None:
            detail["reason"] = masked_reason
        job_id = await _enqueue_restore_job(
            conn,
            doc_id=doc_id,
            target_version_id=target["version_id"],
            payload=payload,
            trace_id=trace_id,
            action="doc_reactivate",
            actor_user_id=ctx.user_id,
            audit_detail=detail,
            ip=ip,
        )

    return _restore_accepted(job_id, warnings, trace_id)


async def get_restore_job(
    pool,
    job_id: UUID,
    ctx: AuthContext,
    trace_id: str,
) -> RestoreJobStatusResponse:
    """6.3 복원 작업 결과 조회. 작업 표 → 결과 표 순으로 읽고, 종류 · 대상 판 · 요청 시각은 감사에서 읽음."""
    scope = scope_predicate(ctx)
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        a_sql, a_args = render(GET_ACTIVE_RESTORE_JOB_SQL, scope=scope, job_id=job_id)
        active = await conn.fetchrow(a_sql, *a_args)
        finished = None
        if active is None:
            f_sql, f_args = render(GET_FINISHED_RESTORE_JOB_SQL, scope=scope, job_id=job_id)
            finished = await conn.fetchrow(f_sql, *f_args)
            if finished is None:
                raise not_found()
        req_audit = await audit.get_restore_request_audit(conn, job_id)

    if active is not None:
        doc_id = active["doc_id"]
        state = "processing" if active["job_status"] == "processing" else "queued"
        result_code = None
        target_version_id = active["target_version_id"]
        requested_at = _to_kst(req_audit["requested_at"] if req_audit is not None else active["created_at"])
        finished_at = None
    else:
        doc_id = finished["doc_id"]
        outcome = finished["outcome"]
        state = outcome if outcome in ("done", "skipped", "failed") else "failed"
        result_code = finished["result_code"]
        target_version_id = (
            req_audit["target_version_id"]
            if req_audit is not None and req_audit["target_version_id"] is not None
            else finished["version_id"]
        )
        requested_at = _to_kst(req_audit["requested_at"]) if req_audit is not None else None
        finished_at = _to_kst(finished["finished_at"])

    return RestoreJobStatusResponse(
        job_id=job_id,
        doc_id=doc_id,
        kind=req_audit["kind"] if req_audit is not None else None,
        target_version_id=target_version_id,
        state=state,
        result_code=result_code,
        requested_at=requested_at,
        finished_at=finished_at,
        trace_id=trace_id,
    )
