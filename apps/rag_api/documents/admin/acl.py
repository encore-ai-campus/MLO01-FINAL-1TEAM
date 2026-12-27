"""문서 관리 열람 값 · 소관 · 존재 공개 3종(documents_admin.md §7)."""
from collections.abc import Collection, Mapping, Sequence
from datetime import date
from typing import Any, NamedTuple

from rag_api.contracts.common import ApiError
from rag_api.contracts.documents_admin import (
    AclRollbackRequest,
    AclUpdateRequest,
    AdminDocumentAclResponse,
    AdminDocumentResponse,
    DiscoverableRequest,
)
from rag_api.documents.admin.access import Access
from rag_api.documents.admin.common import _ACL_KEYS, _conflict, _fetch_managed, _reload, _validate_grade_depts
from rag_api.documents.admin.view import build_document
from rag_api.settings import departments as dept_store
from rag_api.shared.reasons import check_reason
from rag_api.knowledge.rechecks import ask_again
from rag_shared import audit
from rag_shared.current_version import today_kst
from rag_shared.policy.permission import JUDGED_AFTER, Action, Decision, Granted, decide
from rag_shared.policy.protection import can_be_discoverable
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.source_check import DEPT_LEVELS


def acl_refusal(g: Granted, doc: Mapping[str, Any], after: Mapping[str, Any]) -> Decision | None:
    """바뀌는 칸(`after`)마다 필요한 행위가 모두 있어야 함. 막히면 첫 까닭. 존재 공개를 끄는 것은 닫히는 쪽이라 묻지 않음.

    새 소관 부서는 규칙과 견주지 않음: 자기 규칙 밖으로 넘기는 것이 소관 변경이고, 넘긴 뒤의 일은 그때의 소관으로 판정됨."""
    then = {key: after[key] for key in JUDGED_AFTER if key in after}
    needed = ((Action.UPDATE_ACL, "security_level" in after or "allowed_depts" in after), (Action.CHANGE_OWNER, "dept_owner" in after),
              (Action.SET_DISCOVERABLE, after.get("is_discoverable", False)))
    decisions = (decide(g, action, doc, then) for action, changes in needed if changes)
    return next((decision for decision in decisions if not decision.allowed), None)


class InactiveDepts(NamedTuple):
    owner: list[str]
    depts: list[str]


async def _inactive_added(conn, doc: Mapping[str, Any], level: str, depts: Sequence[str], owner: str) -> InactiveDepts:
    """새로 더하는 부서 가운데 없거나 꺼진 것. 이미 든 부서는 묻지 않음: 꺼도 있던 문서는 그대로(서비스 기획서 v2.0 136줄)라 다른 칸을 고칠 수 있어야 함."""
    owners = [owner] if owner != doc["dept_owner"] else []
    added = [dept for dept in depts if dept not in doc["allowed_depts"]] if level in DEPT_LEVELS else []
    active = await dept_store.active_codes(conn, [*owners, *added]) if owners or added else set()
    return InactiveDepts([code for code in owners if code not in active], [code for code in added if code not in active])


async def _commit_acl_change(
    pool, conn, doc: Mapping[str, Any], versions: Sequence[Mapping[str, Any]],
    new_level: str, new_depts: list[str], new_owner: str, new_disc: bool,
    *, action: str, who: Access, cycle: DocumentReviewCycle, day: date,
    warnings: list[str], masked_reason: str | None,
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
        summary = build_document(doc, versions, day, cycle, who=who)
        return AdminDocumentAclResponse(**summary.model_dump(), warnings=warnings, audit_log_id=None, trace_id=who.trace_id)

    if (refused := acl_refusal(who.manage, doc, after)) is not None:
        raise who.refuse(pool, doc_id, Action.UPDATE_ACL, refused)
    await conn.execute(
        "UPDATE document SET security_level = $2, allowed_depts = $3, dept_owner = $4, is_discoverable = $5"
        " WHERE doc_id = $1",
        doc_id, new_level, new_depts, new_owner, new_disc,
    )
    if after.keys() - {"is_discoverable"}:
        await ask_again(conn, doc, after, who.conflict_policy.default)
    detail: dict[str, Any] = {"doc_id": doc_id, **(extra_detail or {}), "before": before, "after": after, "trace_id": who.trace_id}
    if masked_reason is not None:
        detail["reason"] = masked_reason
    log_id = await audit.record(conn, action, who.ctx.user_id, None, detail, who.ip)
    updated_doc, updated_versions = await _reload(conn, doc_id)
    summary = build_document(updated_doc, updated_versions, day, cycle, who=who)
    return AdminDocumentAclResponse(**summary.model_dump(), warnings=warnings, audit_log_id=log_id, trace_id=who.trace_id)


async def update_acl(
    pool,
    doc_id: str,
    body: AclUpdateRequest,
    who: Access,
    cycle: DocumentReviewCycle,
    *,
    today: date | None = None,
    pii_block: Collection[str],
) -> AdminDocumentAclResponse:
    """7.1 열람 값 · 소관 부서 변경. 등급이 B가 아니게 되면 is_discoverable=false."""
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

    masked_reason, warnings = check_reason(body.reason, pii_block)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_managed(pool, conn, who, doc_id, Action.UPDATE_ACL, Action.CHANGE_OWNER)

        new_level = body.security_level if body.security_level is not None else doc["security_level"]
        new_depts = deduped_allowed if deduped_allowed is not None else list(doc["allowed_depts"])
        new_owner = body.dept_owner if body.dept_owner is not None else doc["dept_owner"]
        new_disc = can_be_discoverable(new_level) and doc["is_discoverable"]
        added = await _inactive_added(conn, doc, new_level, new_depts, new_owner)
        if added.owner:
            raise ApiError(422, "VALIDATION_FAILED", "dept_owner: 활성 부서 코드가 아닙니다.", {"field": "dept_owner"})
        if added.depts:
            raise ApiError(422, "VALIDATION_FAILED", "allowed_depts: 활성 부서 코드만 넣을 수 있습니다.", {"field": "allowed_depts"})

        return await _commit_acl_change(
            pool, conn, doc, versions, new_level, new_depts, new_owner, new_disc,
            action="doc_acl_update", who=who, cycle=cycle, day=day,
            warnings=warnings, masked_reason=masked_reason,
        )


async def rollback_acl(
    pool,
    doc_id: str,
    body: AclRollbackRequest,
    who: Access,
    cycle: DocumentReviewCycle,
    *,
    today: date | None = None,
    pii_block: Collection[str],
) -> AdminDocumentAclResponse:
    """7.2 열람 값 · 소관 부서 되돌리기. 합친 값이 유효하지 않으면 409 ROLLBACK_INVALID."""
    masked_reason, warnings = check_reason(body.reason, pii_block)
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_managed(pool, conn, who, doc_id, Action.UPDATE_ACL, Action.CHANGE_OWNER)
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
            target_disc = can_be_discoverable(target_level) and doc["is_discoverable"]

        bad_field, target_depts = _validate_grade_depts(target_level, target_depts_raw)
        if (
            bad_field is not None
            or target_depts is None
            or not isinstance(target_owner, str)
            or not target_owner
            or not isinstance(target_disc, bool)
            or (target_disc and not can_be_discoverable(target_level))
        ):
            raise _conflict("ROLLBACK_INVALID", "되돌릴 열람 값이 현재 문서 등급 규칙과 맞지 않습니다.")

        if any(await _inactive_added(conn, doc, target_level, target_depts, target_owner)):
            raise _conflict("ROLLBACK_INVALID", "되돌릴 부서 코드가 비활성 상태이거나 존재하지 않습니다.")

        return await _commit_acl_change(
            pool, conn, doc, versions, target_level, target_depts, target_owner, target_disc,
            action="doc_acl_rollback", who=who, cycle=cycle, day=day,
            warnings=warnings, masked_reason=masked_reason,
            extra_detail={"log_id": str(body.log_id)},
        )


async def set_discoverable(
    pool,
    doc_id: str,
    body: DiscoverableRequest,
    who: Access,
    cycle: DocumentReviewCycle,
    *,
    today: date | None = None,
) -> AdminDocumentResponse:
    """7.3 존재 공개 표시. B급 검사를 먼저(409 NOT_GRADE_B), 같은 값이면 200 · 감사 0건."""
    day = today or today_kst()

    async with pool.acquire() as conn, conn.transaction():
        doc, versions = await _fetch_managed(pool, conn, who, doc_id, Action.SET_DISCOVERABLE)
        if not can_be_discoverable(doc["security_level"]):
            raise _conflict("NOT_GRADE_B", "B급 문서만 존재 공개 표시를 바꿀 수 있습니다.")

        if doc["is_discoverable"] == body.is_discoverable:
            summary = build_document(doc, versions, day, cycle, who=who)
            return AdminDocumentResponse(**summary.model_dump(), warnings=[], trace_id=who.trace_id)

        await conn.execute("UPDATE document SET is_discoverable = $2 WHERE doc_id = $1", doc_id, body.is_discoverable)
        await audit.record(
            conn,
            "doc_acl_update",
            who.ctx.user_id,
            None,
            {
                "doc_id": doc_id,
                "before": {"is_discoverable": doc["is_discoverable"]},
                "after": {"is_discoverable": body.is_discoverable},
                "trace_id": who.trace_id,
            },
            who.ip,
        )
        updated_doc, updated_versions = await _reload(conn, doc_id)

    summary = build_document(updated_doc, updated_versions, day, cycle, who=who)
    return AdminDocumentResponse(**summary.model_dump(), warnings=[], trace_id=who.trace_id)
