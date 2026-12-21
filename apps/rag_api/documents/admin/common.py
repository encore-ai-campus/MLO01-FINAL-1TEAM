"""문서 관리 API 공용 SQL · 소관 범위 · 판/문서 빌더 · 검증 헬퍼(documents_admin.md §2~§7).

문서 · 청크를 읽는 모든 문서 관리 SQL 상수 12종은 이 모듈에만 위치하며,
READS_DOCS 대상 SQL 은 모두 `{scope}`(ADMIN=TRUE, DEPT_MANAGER=`d.dept_owner = $?`)를 강제합니다.
"""
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, NamedTuple

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError, add_months
from rag_api.contracts.documents_admin import (
    AdminDocument,
    CurrentVersionSummary,
    DiffHunk,
    DocumentFlags,
    PendingVersionSummary,
)
from rag_api.documents.service import HEAD_CHARS, not_found, version_level
from rag_api.knowledge_engine.acl import visible_set
from rag_api.shared.config import Config
from rag_api.shared.reasons import check_reason  # noqa: F401
from rag_shared.current_version import KST
from rag_shared.source_check import DOC_TYPES, SECURITY_LEVELS, WHOLE, approval_scope_fits
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import (
    DesignatedReviewerRule,
    DocumentWorkflowPolicy,
    REVIEW_REASONS,
    evaluate_review,
    startup_workflow_policy,
)

_CLASSIFY_REASONS = REVIEW_REASONS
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
       v.effective_to, v.created_at, v.pii_purged_at, v.uploaded_by, left(v.raw_markdown, {head}) AS head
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
       v.effective_to, v.created_at, v.pii_purged_at, v.uploaded_by, left(v.raw_markdown, {head}) AS head,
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
       v.effective_to, v.created_at, v.pii_purged_at, v.uploaded_by, left(v.raw_markdown, {head}) AS head,
       v.content_hash, public.fn_parse_doc_version_key(v.doc_version) AS version_key
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = {doc_id}
ORDER BY public.fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
"""

DIFF_VERSION_SQL = """
SELECT v.version_id, v.doc_id, v.doc_version, v.version_status, v.effective_from,
       v.effective_to, v.created_at, v.uploaded_by, v.content_hash, v.raw_markdown, left(v.raw_markdown, {head}) AS head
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
SELECT j.job_id, j.job_status, j.doc_id, j.target_version_id, j.created_at,
       d.dept_owner, d.doc_type, d.security_level, d.allowed_depts
FROM pipeline_job j
JOIN document d ON d.doc_id = j.doc_id
WHERE {scope} AND j.job_id = {job_id} AND j.job_type = 'restore'
"""

GET_FINISHED_RESTORE_JOB_SQL = """
SELECT r.job_id, r.doc_lineage_key AS doc_id, r.outcome, r.result_code, r.version_id, r.finished_at,
       d.dept_owner, d.doc_type, d.security_level, d.allowed_depts
FROM pipeline_job_result r
JOIN document d ON d.doc_id = r.doc_lineage_key
WHERE {scope} AND r.job_id = {job_id} AND r.job_type = 'restore'
"""


def _or_sql(clauses: Sequence[Sql]) -> Sql:
    if not clauses:
        return Sql("FALSE")
    combined = clauses[0]
    for clause in clauses[1:]:
        combined = combined + Sql(" OR ") + clause
    return Sql("(") + combined + Sql(")")


def _non_outside_grade_a_sql(ctx: AuthContext, d: str) -> Sql:
    own = sorted(_own_depts(ctx))
    if own:
        return Sql(f"NOT ({d}.security_level = 'A' AND NOT ({d}.allowed_depts && $?::text[]))", (own,))
    return Sql(f"{d}.security_level <> 'A'")


def _designated_sql(rules: Sequence[DesignatedReviewerRule], d: str) -> Sql | None:
    clauses: list[Sql] = []
    for rule in rules:
        types = list(rule.doc_types)
        if "*" in rule.dept_codes:
            clauses.append(Sql(f"{d}.doc_type = ANY($?::text[])", (types,)))
        else:
            clauses.append(
                Sql(f"({d}.dept_owner = ANY($?::text[]) AND {d}.doc_type = ANY($?::text[]))",
                    (list(rule.dept_codes), types))
            )
    return _or_sql(clauses) if clauses else None


def scope_predicate(
    ctx: AuthContext,
    d: str = "d",
    *,
    policy: DocumentWorkflowPolicy | None = None,
    include_designated: bool = False,
    require_pending_for_designated: bool = True,
    exclude_outside_grade_a: bool = True,
) -> Sql:
    """관리·검수 범위 조각(`{scope}`):
    - ADMIN: TRUE
    - DEPT_MANAGER: 본인 소관 부서(겸직 제외); `include_designated=True`일 때만 지정 검수자 규칙(비소속 A급·pending_review 조건 포함) 합산
    - 지정 검수자 단독 계정: `include_designated=True`일 때만 매칭 (dept_owner, doc_type) (+ 비소속 A급 SQL 제외 + pending_review 존재 강제)."""
    if ctx.role == "ADMIN":
        return Sql("TRUE")
    pol = policy if policy is not None else startup_workflow_policy()
    designated = pol.designated_rules_for(ctx.user_id) if include_designated else ()
    if ctx.role == "DEPT_MANAGER":
        branches: list[Sql] = []
        if ctx.dept_code:
            branches.append(Sql(f"{d}.dept_owner = $?", (ctx.dept_code,)))
        if include_designated and designated:
            d_sql = _designated_sql(designated, d)
            if d_sql is not None:
                if exclude_outside_grade_a:
                    d_sql = Sql("(") + d_sql + Sql(" AND ") + _non_outside_grade_a_sql(ctx, d) + Sql(")")
                if require_pending_for_designated:
                    d_sql = Sql("(") + d_sql + Sql(
                        f" AND EXISTS (SELECT 1 FROM document_version pv WHERE pv.doc_id = {d}.doc_id AND pv.version_status = 'pending_review')"
                    ) + Sql(")")
                branches.append(d_sql)
        return _or_sql(branches)

    if not include_designated:
        return Sql("FALSE")

    branches = []
    role_rule = pol.review.roles.get(ctx.role) if ctx.role is not None else None
    if role_rule is not None and (role_rule.can_approve or role_rule.can_reject):
        types = list(role_rule.doc_types)
        if role_rule.scope == "all":
            branches.append(Sql(f"{d}.doc_type = ANY($?::text[])", (types,)))
        elif ctx.dept_code:
            branches.append(Sql(f"({d}.dept_owner = $? AND {d}.doc_type = ANY($?::text[]))", (ctx.dept_code, types)))
    if designated:
        d_sql = _designated_sql(designated, d)
        if d_sql is not None:
            branches.append(d_sql)
    if not branches:
        return Sql("FALSE")
    pred = _or_sql(branches)
    if exclude_outside_grade_a:
        pred = pred + Sql(" AND ") + _non_outside_grade_a_sql(ctx, d)
    if require_pending_for_designated:
        pred = pred + Sql(
            f" AND EXISTS (SELECT 1 FROM document_version pv WHERE pv.doc_id = {d}.doc_id AND pv.version_status = 'pending_review')"
        )
    return Sql("(") + pred + Sql(")")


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


class ReviewAccess(NamedTuple):
    blocked: bool  # 404 + acl_denied(via=review)
    reason: str | None  # 소속 밖 A급이면 grade_a_denied, 머리말을 못 읽으면 header_unreadable(통과한 ADMIN 도 값이 있음 → 변경점 doc_view)


def _review_access(ctx: AuthContext, doc: Mapping[str, Any], target: Mapping[str, Any]) -> ReviewAccess:
    """검수 화면(변경점 · 반려 · 승인) 권한: 문서의 지금 열람 값과 대상 판 머리말(`target["head"]`, HEAD_CHARS 자)의 열람 값을 둘 다 봄.
    어느 한쪽이든 소속 밖 A급이거나 머리말을 못 읽으면(닫힘 쪽) ADMIN 만 통과. 판의 등급은 `version_level`(머리말에 없으면 문서 등급),
    A급 판의 열람 부서는 머리말 `allowed_depts`(문자열 목록이 아니면 못 읽음)."""
    own = _own_depts(ctx)
    meta = split_header(target["head"])[0]
    allowed = meta.get("allowed_depts")
    if doc["security_level"] == "A" and not (own & set(doc["allowed_depts"])):
        reason = "grade_a_denied"
    elif not meta:
        reason = "header_unreadable"
    elif version_level(meta, doc["security_level"]) != "A":
        reason = None
    elif not (isinstance(allowed, list) and all(isinstance(a, str) for a in allowed)):
        reason = "header_unreadable"
    else:
        reason = None if own & set(allowed) else "grade_a_denied"
    return ReviewAccess(reason is not None and ctx.role != "ADMIN", reason)


def can_view_rejection(ctx: AuthContext, allowed_depts: Sequence[str]) -> bool:
    """반려 이력 공개 범위(22차 3-1 · P1-1): ADMIN 은 전 문서, DEPT_MANAGER 는 열람 집합 교집합, 그 외 비공개."""
    if ctx.role not in ("ADMIN", "DEPT_MANAGER"):
        return False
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


def valid_pending_doc_type(meta: Mapping[str, Any]) -> str | None:
    """P1-2 이중 doc_type 검사용: 유효한 DOC_TYPES 값만 반환해 깨진 머리말은 워커(DATA:HEADER_INVALID)나 반려로 넘긴다."""
    raw = meta.get("doc_type")
    return raw if isinstance(raw, str) and raw in DOC_TYPES else None


def _pending_reason_from_header(ver: Mapping[str, Any], fallback_reason: str | None) -> str | None:
    return _classify_reason(split_header(ver["head"])[0], fallback_reason)


def build_document(
    doc_row: Mapping[str, Any],
    versions: Sequence[Mapping[str, Any]],
    today: date,
    cfg: Config,
    *,
    ctx: AuthContext | None = None,
    policy: DocumentWorkflowPolicy | None = None,
) -> AdminDocument:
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
        can_approve = approval_scope_fits(doc_row, p_meta)  # 문서 열람 값이 대기 판보다 넓으면 승인 접수가 409
        can_reject = True
        if ctx is not None:
            pol = policy if policy is not None else startup_workflow_policy()
            p_doc_type = valid_pending_doc_type(p_meta)
            uploaded_by = pending_row["uploaded_by"] if "uploaded_by" in pending_row else None
            # 검수 화면 권한(_review_access)에 막히는 대기 판은 버튼도 false(눌러도 404)
            reviewable = not _review_access(ctx, doc_row, pending_row).blocked
            approvable = reviewable and can_approve
            can_approve = approvable and evaluate_review(
                pol,
                ctx,
                doc_dept_owner=doc_row["dept_owner"],
                doc_type=doc_row["doc_type"],
                pending_doc_type=p_doc_type,
                uploaded_by=uploaded_by,
                action="approve",
            ).allowed
            can_reject = reviewable and evaluate_review(
                pol,
                ctx,
                doc_dept_owner=doc_row["dept_owner"],
                doc_type=doc_row["doc_type"],
                pending_doc_type=p_doc_type,
                uploaded_by=uploaded_by,
                action="reject",
            ).allowed
        pending = PendingVersionSummary(
            version_id=pending_row["version_id"],
            doc_version=pending_row["doc_version"],
            review_reason=_classify_reason(p_meta, doc_row["review_reason"]),
            recommended_dept_owner=rec_owner,
            effective_from=pending_row["effective_from"],
            uploaded_at=_to_kst(pending_row["created_at"]),
            can_approve=can_approve,
            can_reject=can_reject,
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


def _conflict(reason: str, message: str, **detail: Any) -> ApiError:
    return ApiError(409, "CONFLICT", message, {"detail": {"reason": reason, **detail}})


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


async def _fetch_doc_and_versions(
    conn,
    ctx: AuthContext,
    doc_id: str,
    *,
    lock: bool = False,
    policy: DocumentWorkflowPolicy | None = None,
    include_designated: bool = False,
    require_pending_for_designated: bool = True,
    exclude_outside_grade_a: bool = True,
):
    scope = scope_predicate(
        ctx,
        policy=policy,
        include_designated=include_designated,
        require_pending_for_designated=require_pending_for_designated,
        exclude_outside_grade_a=exclude_outside_grade_a,
    )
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
