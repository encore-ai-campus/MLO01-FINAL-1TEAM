"""문서 관리 API 공용 SQL · 문서 읽기 · 검증 헬퍼(documents_admin.md §2~§7). 권한은 `access`, 응답 만들기는 `view`.

문서 · 청크를 읽는 모든 문서 관리 SQL 상수 12종은 이 모듈에만 위치하며,
READS_DOCS 대상 SQL 은 모두 `{scope}`(회사 규칙으로 보이는 문서, `manageable_docs`)를 강제합니다.
"""
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Any

from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import DiffHunk
from rag_api.documents.admin.access import VIA_REVIEW, Access, manageable_docs, via_of
from rag_api.documents.service import HEAD_CHARS, not_found
from rag_shared.current_version import KST
from rag_shared.policy.document_view import not_view_sql, viewer
from rag_shared.policy.permission import Action, decide
from rag_shared.policy.protection import denial_reason
from rag_shared.source_check import SECURITY_LEVELS, _grade_fits_depts
from rag_shared.sql import Sql, render
from rag_shared.version_header import split_header
from rag_shared.workflow_policy import REVIEW_REASONS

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


async def not_opened(pool, conn, who: Access, doc_id: str, via: str) -> ApiError:
    """그 번호로 관리할 문서를 찾지 못했을 때 던질 404. 볼 수 없는 문서면 소관이 아니어도 `acl_denied` 를 남김(서비스 기획서 v2.0 46줄).
    볼 수 없는 문서 · 소관이 아닌 문서 · 없는 문서의 답과 조회 횟수가 같도록 늘 한 번 더 읽음."""
    sql, args = render(GET_DOC_SQL, scope=not_view_sql(viewer(who.ctx)), doc_id=doc_id)
    unseen = await conn.fetchrow(sql, *args)
    return not_found() if unseen is None else who.hide(pool, doc_id, via, denial_reason(unseen["security_level"]))


async def _fetch_doc_and_versions(conn, doc_id: str, scope: Sql, *, lock: bool = False):
    """`scope` 안의 문서와 모든 판. 문서가 없으면 (None, [])."""
    sql, args = render(LOCK_DOC_SQL if lock else GET_DOC_SQL, scope=scope, doc_id=doc_id)
    doc = await conn.fetchrow(sql, *args)
    if doc is None:
        return None, []
    v_sql, v_args = render(DOC_VERSIONS_SQL, scope=scope, doc_id=doc_id, head=HEAD_CHARS)
    versions = await conn.fetch(v_sql, *v_args)
    return doc, versions


async def _fetch_reviewed(pool, conn, who: Access, doc_id: str):
    """승인 · 반려할 문서를 잠그고 읽음. 대기 판의 머리말은 대상 판을 찾은 뒤 `_review_access` 가 봄."""
    doc, versions = await _fetch_doc_and_versions(conn, doc_id, manageable_docs(who, review=True), lock=True)
    if doc is None:
        raise await not_opened(pool, conn, who, doc_id, VIA_REVIEW)
    return doc, versions


async def _fetch_managed(pool, conn, who: Access, doc_id: str, *actions: Action):
    """`actions` 가운데 하나라도 할 수 있는 문서를 잠그고 읽음. 바뀔 값은 아직 몰라 지금 문서로 묻고, 바꾸기 직전에 다시 물음."""
    doc, versions = await _fetch_doc_and_versions(conn, doc_id, manageable_docs(who, review=False), lock=True)
    if doc is None:
        raise await not_opened(pool, conn, who, doc_id, via_of(actions[0]))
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
