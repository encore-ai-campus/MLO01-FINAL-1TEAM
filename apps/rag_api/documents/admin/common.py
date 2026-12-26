"""문서 관리 API 공용 SQL · 요청자의 권한 · 판/문서 빌더 · 검증 헬퍼(documents_admin.md §2~§7).

문서 · 청크를 읽는 모든 문서 관리 SQL 상수 12종은 이 모듈에만 위치하며,
READS_DOCS 대상 SQL 은 모두 `{scope}`(회사 규칙으로 보이는 문서, `manageable_docs`)를 강제합니다.
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, NamedTuple, get_args

from rag_api.auth.context import AuthContext
from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import (
    AdminDocument,
    CurrentVersionSummary,
    DiffHunk,
    DocumentFlags,
    PendingVersionSummary,
)
from rag_api.documents.service import HEAD_CHARS, audit_later, denial_detail, not_found, version_level
from rag_api.knowledge_engine.acl import visible_set
from rag_api.shared.reasons import check_reason  # noqa: F401
from rag_shared.current_version import KST
from rag_shared.policy import permission
from rag_shared.policy.permission import Action, Decision, Granted, covers, decide
from rag_shared.policy.permission_sql import any_of, visible_clauses
from rag_shared.policy.protection import Gate, blocks, is_outside, passes_outside
from rag_shared.policy_settings.document_permissions import ManageAction
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.review_cycle import review_due_on
from rag_shared.source_check import DOC_TYPES, SECURITY_LEVELS, _grade_fits_depts, approval_scope_fits
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import REVIEW_REASONS, DocumentWorkflowPolicy, evaluate_review

_CLASSIFY_REASONS = REVIEW_REASONS
_MANAGE_ACTIONS = tuple(map(Action, get_args(ManageAction)))
_VIA = {Action.ROLLBACK: "rollback", Action.REACTIVATE: "reactivate", Action.UPDATE_ACL: "acl", Action.CHANGE_OWNER: "acl"}  # 막혔을 때 감사의 길. 그 밖의 관리 행위는 `manage`
VIA_REVIEW = "review"  # 행위가 아닌 길: 상세 · 변경점 · 승인 · 반려 · 복원 결과
_ACL_KEYS = frozenset({"security_level", "allowed_depts", "is_discoverable", "dept_owner"})

LIST_DOCS_SQL = """
SELECT d.doc_id, d.title, d.doc_type, d.dept_owner, d.security_level, d.allowed_depts,
       d.is_discoverable, d.review_reason, d.is_admin_review_needed, d.last_verified_at,
       d.current_version_id, d.is_abandoned, d.abandoned_at, d.updated_at
FROM document d
WHERE {scope}{extra}
ORDER BY d.doc_id ASC
"""

_VERSION_ROW = """
SELECT v.version_id, v.doc_id, v.doc_version, v.version_status, v.effective_from,
       v.effective_to, v.created_at, v.pii_purged_at, v.uploaded_by, v.source_format, v.convert_warnings,
       left(v.raw_markdown, {head}) AS head"""  # 판 하나를 문서 모양으로 만들 때 읽는 칸(`build_document`)

VERSIONS_FOR_DOCS_SQL = _VERSION_ROW + """
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = ANY({doc_ids}::text[])
ORDER BY public.fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
"""

# last_published_version_id: 지금 게시 중이거나 마지막으로 게시된 판, 현행이 아닌 동안 열람 값이 넓어졌으면 NULL(DB 트리거만 씀). 칸이 없는 DB(증분 20261226_03 전)에서도 NULL 로 읽힘
GET_DOC_SQL = """
SELECT (to_jsonb(d) ->> 'last_published_version_id')::uuid AS last_published_version_id, d.doc_id, d.title, d.doc_type, d.dept_owner, d.security_level, d.allowed_depts,
       d.is_discoverable, d.review_reason, d.is_admin_review_needed, d.last_verified_at,
       d.current_version_id, d.is_abandoned, d.abandoned_at, d.updated_at
FROM document d
WHERE {scope} AND d.doc_id = {doc_id}
"""

LOCK_DOC_SQL = GET_DOC_SQL + "FOR UPDATE\n"

DETAIL_VERSIONS_SQL = _VERSION_ROW + """,
       (EXISTS (SELECT 1 FROM chunk c WHERE c.version_id = v.version_id AND c.doc_id = d.doc_id)
        OR EXISTS (SELECT 1 FROM chunk_history ch WHERE ch.version_id = v.version_id AND ch.doc_id = d.doc_id)
       ) AS has_chunks
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = {doc_id}
ORDER BY public.fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
"""

DOC_VERSIONS_SQL = _VERSION_ROW + """,
       v.content_hash, public.fn_parse_doc_version_key(v.doc_version) AS version_key
FROM document_version v
JOIN document d ON d.doc_id = v.doc_id
WHERE {scope} AND d.doc_id = {doc_id}
ORDER BY public.fn_parse_doc_version_key(v.doc_version) DESC, v.created_at DESC
"""

DIFF_VERSION_SQL = """
SELECT v.version_id, v.doc_id, v.doc_version, v.version_status, v.effective_from,
       v.effective_to, v.created_at, v.uploaded_by, v.content_hash, v.source_format, v.pii_purged_at, v.raw_markdown, left(v.raw_markdown, {head}) AS head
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


@dataclass(frozen=True)
class Access:
    """요청자와, 이 요청에 고정한 회사 규칙 가운데 그 사람에게 맞는 것."""
    ctx: AuthContext
    manage: Granted  # 문서 관리 규칙
    review: Granted  # 검수 규칙(역할 · 지정 검수자)
    workflow: DocumentWorkflowPolicy  # 자기 승인 금지
    trace_id: str
    ip: str | None = None

    def reviews(self, doc: Mapping[str, Any]) -> bool:
        """검수 규칙이 이 문서에 닿고, 핵심 보호가 숨기지 않음(검수 대기 판이 있는지는 부르는 쪽이 봄)."""
        return any(covers(rule, self.ctx, doc) for rule in self.review.rules) and not blocks(Gate.RECORD, self.ctx, doc)

    def hide(self, pool, doc_id: str, via: str, reason: str = "grade_a_denied") -> ApiError:
        """핵심 보호가 숨기는 문서: `acl_denied` 를 남기고, 던질 오류는 없는 문서와 같은 404."""
        audit_later(pool, self.trace_id, self.ctx.user_id, denial_detail(self.ctx, doc_id, via, reason, self.trace_id), self.ip)
        return not_found()

    def refuse(self, pool, doc_id: str, action: Action, refused: Decision) -> ApiError:
        """던질 오류. 보이는 문서면 403 이고, 규칙이 아니라 핵심 보호가 막았을 때만 감사에 남김."""
        hidden = self.hide(pool, doc_id, _VIA.get(action, "manage")) if refused.reason == "grade_a_denied" else None
        return hidden if hidden and refused.hidden else ApiError(403, "ROLE_REQUIRED", "이 문서에 이 일을 할 권한이 없습니다.")


def manageable_docs(who: Access, *, review: bool, pending: bool = True, protect: bool = True) -> Sql:
    """이 사람에게 보이는 문서(`{scope}`): 관리 규칙의 문서, `review` 면 검수 규칙의 문서도(`pending` 이면 검수 대기 판이 있는 것만).

    `protect=False` 는 문서 하나를 부르는 자리만: 소속 밖 A급을 읽은 뒤에 막고 감사를 남김."""
    found = visible_clauses(who.manage, protect=protect)
    if review:
        waiting = " AND EXISTS (SELECT 1 FROM document_version pv WHERE pv.doc_id = d.doc_id AND pv.version_status = 'pending_review')"
        found += [Sql("(") + clause + Sql(waiting + ")") if pending else clause
                  for clause in visible_clauses(who.review, protect=protect) if clause not in found]
    return any_of(found)


def allowed_actions(who: Access, doc: Mapping[str, Any], *, pending: bool) -> list[str]:
    """이 문서에 할 수 있는 관리 행위(화면의 버튼). 권한만 말하고 문서의 상태는 안 봄. 검수하느라 보이는 문서는 `browse` 뿐."""
    found = permission.allowed_actions(who.manage, doc, _MANAGE_ACTIONS)
    return found or (["browse"] if pending and who.reviews(doc) else [])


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


class ReviewAccess(NamedTuple):
    blocked: bool  # 404 + acl_denied(via=review)
    reason: str | None  # 소속 밖 A급이면 grade_a_denied, 머리말을 못 읽으면 header_unreadable(통과한 ADMIN 도 값이 있음 → 변경점 doc_view)


def _review_access(ctx: AuthContext, doc: Mapping[str, Any], target: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> ReviewAccess:
    """검수 화면(변경점 · 반려 · 승인) 권한: 문서의 지금 열람 값과 대상 판 머리말(`target["head"]`, HEAD_CHARS 자)의 열람 값을 둘 다 봄.
    어느 한쪽이든 소속 밖 A급이거나 머리말을 못 읽으면(닫힘 쪽) `Gate.REVIEW` 를 지나가는 사람(ADMIN)만 통과. 판의 등급은 `version_level`(머리말에 없으면 문서 등급),
    A급 판의 열람 부서는 머리말 `allowed_depts`(문자열 목록이 아니면 못 읽음). `meta` 는 부르는 쪽이 이미 읽은 `target["head"]` 의 머리말."""
    if meta is None:
        meta = split_header(target["head"])[0]
    allowed = meta.get("allowed_depts")
    readable = isinstance(allowed, list) and all(isinstance(a, str) for a in allowed)
    if is_outside(ctx, doc["security_level"], doc["allowed_depts"]):
        reason = "grade_a_denied"
    elif not meta:
        reason = "header_unreadable"
    elif is_outside(ctx, version_level(meta, doc["security_level"]), allowed if readable else ()):
        reason = "grade_a_denied" if readable else "header_unreadable"
    else:
        reason = None
    return ReviewAccess(reason is not None and not passes_outside(Gate.REVIEW, ctx), reason)


def can_view_rejection(who: Access, doc: Mapping[str, Any]) -> bool:
    """반려 이력 공개 범위(22차 3-1 · P1-1): 규칙이 허용하고, 그 문서를 볼 수 있을 때."""
    if not decide(who.manage, Action.VIEW_REJECTIONS, doc).allowed:
        return False
    depts = visible_set(who.ctx)
    return depts is None or bool(set(depts) & set(doc["allowed_depts"]))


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


def check_can_view_version(who: Access, doc: Mapping[str, Any], target: Mapping[str, Any]) -> None:
    """검수하려고 판을 볼 수 있는지(변경점 · 바뀐 글 받기). 아니면 403. 문서 종류는 그 판의 머리말에서."""
    meta, _ = split_header(target["raw_markdown"] or "")
    decision = evaluate_review(who.workflow, who.ctx, doc, pending_doc_type=valid_pending_doc_type(meta),
                               uploaded_by=target["uploaded_by"], action="view")
    if not decision.allowed:
        raise ApiError(403, decision.error_code, decision.message)


def _pending_reason_from_header(ver: Mapping[str, Any], fallback_reason: str | None) -> str | None:
    return _classify_reason(split_header(ver["head"])[0], fallback_reason)


def build_document(
    doc_row: Mapping[str, Any],
    versions: Sequence[Mapping[str, Any]],
    today: date,
    cycle: DocumentReviewCycle,
    *,
    who: Access | None = None,
    pending_meta: Mapping[str, Any] | None = None,
) -> AdminDocument:
    """문서 행 + 판 목록 → 명세 §2 공통 문서 모양. `who` 가 있으면 그 사람이 할 수 있는 일을 채움.
    `pending_meta` 는 부르는 쪽이 이미 읽은 대기 판의 머리말."""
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
        p_meta = split_header(pending_row["head"])[0] if pending_meta is None else pending_meta
        rec_owner = p_meta.get("dept_owner")
        if not isinstance(rec_owner, str) or not rec_owner.strip():
            rec_owner = doc_row["dept_owner"]
        can_approve = approval_scope_fits(doc_row, p_meta)  # 문서 열람 값이 대기 판보다 넓으면 승인 접수가 409
        can_reject = True
        if who is not None:
            p_doc_type = valid_pending_doc_type(p_meta)
            uploaded_by = pending_row["uploaded_by"] if "uploaded_by" in pending_row else None
            # 검수 화면 권한(_review_access)에 막히는 대기 판은 버튼도 false(눌러도 404)
            reviewable = not _review_access(who.ctx, doc_row, pending_row, p_meta).blocked
            approvable = reviewable and can_approve
            can_approve = approvable and evaluate_review(
                who.workflow, who.ctx, doc_row, pending_doc_type=p_doc_type, uploaded_by=uploaded_by, action="approve").allowed
            can_reject = reviewable and evaluate_review(
                who.workflow, who.ctx, doc_row, pending_doc_type=p_doc_type, uploaded_by=uploaded_by, action="reject").allowed
        pending = PendingVersionSummary(
            version_id=pending_row["version_id"],
            doc_version=pending_row["doc_version"],
            review_reason=_classify_reason(p_meta, doc_row["review_reason"]),
            recommended_dept_owner=rec_owner,
            effective_from=pending_row["effective_from"],
            uploaded_at=_to_kst(pending_row["created_at"]),
            can_approve=can_approve,
            can_reject=can_reject,
            source_format=pending_row["source_format"],
            warnings=pending_row["convert_warnings"],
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
        verify_due_on = review_due_on({**doc_row, "created_at": current_row["created_at"], "head": current_row["head"]}, cycle)
        unverified = verify_due_on < today
        expiring = (
            current_row["effective_to"] is not None
            and current_row["effective_to"] <= today + timedelta(days=cycle.expiry_notice_days)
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
        allowed_actions=[] if who is None else allowed_actions(who, doc_row, pending=pending_row is not None),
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
    return (None, deduped) if _grade_fits_depts(level, deduped) else ("allowed_depts", None)


async def _fetch_doc_and_versions(conn, doc_id: str, scope: Sql, *, lock: bool = False):
    """`scope` 안의 문서와 모든 판. 없으면 404."""
    sql, args = render(LOCK_DOC_SQL if lock else GET_DOC_SQL, scope=scope, doc_id=doc_id)
    doc = await conn.fetchrow(sql, *args)
    if doc is None:
        raise not_found()
    v_sql, v_args = render(DOC_VERSIONS_SQL, scope=scope, doc_id=doc_id, head=HEAD_CHARS)
    versions = await conn.fetch(v_sql, *v_args)
    return doc, versions


async def _fetch_reviewed(conn, who: Access, doc_id: str):
    """승인 · 반려할 문서를 잠그고 읽음. A급과 머리말은 대상 판을 찾은 뒤 `_review_access` 가 봄."""
    return await _fetch_doc_and_versions(conn, doc_id, manageable_docs(who, review=True, protect=False), lock=True)


async def _fetch_managed(pool, conn, who: Access, doc_id: str, *actions: Action):
    """`actions` 가운데 하나라도 할 수 있는 문서를 잠그고 읽음. 바뀔 값은 아직 몰라 지금 문서로 묻고, 바꾸기 직전에 다시 물음."""
    doc, versions = await _fetch_doc_and_versions(conn, doc_id, manageable_docs(who, review=False, protect=False), lock=True)
    decisions = [decide(who.manage, action, doc, doc) for action in actions]
    if not any(decision.allowed for decision in decisions):
        raise who.refuse(pool, doc_id, actions[0], decisions[0])
    return doc, versions


async def _reload(conn, doc_id: str):
    """바꾼 뒤의 문서. 권한은 이미 봤고, 바꾼 값 때문에 규칙 밖이 됐을 수 있어 다시 걸지 않음."""
    return await _fetch_doc_and_versions(conn, doc_id, Sql("TRUE"))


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
