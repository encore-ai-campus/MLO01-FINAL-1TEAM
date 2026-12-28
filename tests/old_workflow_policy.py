"""올리기 · 검수의 판정을 규칙 하나로 모으기 전(`fa04b9ee`)의 모습. 앱은 쓰지 않고, 옛 설정을 바꿔 읽은 답이 그때와 같은지 견주는 기준."""
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from readers import default_reader
from rag_pipeline import ingestion
from rag_pipeline.document_lookup import DocInfo
from rag_shared.auth_context import AuthContext
from rag_shared.errors import NOT_ALLOWED, ApiError
from rag_shared.policy.permission import Action, Rule, covers, granted
from rag_shared.policy.who import Who
from rag_shared.policy.protection import denial_reason
from rag_shared.policy_settings.document_workflow_policy import ALL_ROLES, DesignatedReviewerRule, DocumentWorkflowPolicy, RoleReviewRule
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions, from_workflow_policy
from rag_shared.source_check import security_level
from rag_shared.source_header import invalid
from rag_shared.upload_formats import MARKDOWN

_ALL_DOC_TYPES = ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"]
_STAFF_UPLOAD = {"enabled": True, "allowed_doc_types": ["ojt_guide", "standard_template", "benchmark_reference"],
                 "allowed_security_levels": ["B", "C"], "allowed_modes": ["new", "new_version"]}
_FULL_REVIEW = {"doc_types": _ALL_DOC_TYPES, "can_approve": True, "can_reject": True}
# 옮기기 전에 회사가 안 바꿨을 때의 값
DEFAULT_WORKFLOW_POLICY = DocumentWorkflowPolicy.model_validate({
    "upload": {
        "non_admin_own_dept_only": True,
        "allow_doc_type_change_roles": ["ADMIN"],
        "block_overwrite_pending_review": True,
        "roles": {
            "ADMIN": {"enabled": True, "allowed_doc_types": _ALL_DOC_TYPES, "allowed_security_levels": ["A", "B", "C", "D"],
                      "allowed_modes": ["new", "new_version"], "auto_publish_doc_types": _ALL_DOC_TYPES,
                      "auto_publish_security_levels": ["A", "B", "C", "D"], "auto_publish_modes": ["new", "new_version"]},
            "DEPT_MANAGER": {"enabled": True, "allowed_doc_types": _ALL_DOC_TYPES,
                             "allowed_security_levels": ["A", "B", "C", "D"], "allowed_modes": ["new", "new_version"]},
            "EMPLOYEE": _STAFF_UPLOAD,
            "NEW_HIRE": _STAFF_UPLOAD,
        },
    },
    "review": {
        "block_self_approval_roles": ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"],
        "block_self_reject_roles": [],
        "roles": {"ADMIN": {"scope": "all", **_FULL_REVIEW}, "DEPT_MANAGER": {"scope": "own_dept", **_FULL_REVIEW}},
        "designated_reviewers": [],
    },
})


def read_old(raw: dict) -> UploadReviewPermissions:
    """회사가 옛 설정으로 저장해 둔 값을 앱이 읽는 그대로."""
    return from_workflow_policy(DocumentWorkflowPolicy.model_validate(raw))


class ReviewRule(Rule):
    actions: tuple[Literal["browse", "approve", "reject"], ...]
    scope: Literal["all", "own_dept"] | tuple[str, ...]  # 이 설정은 부서 이름을 가리지 않고 받아 왔음


def _review_actions(rule: RoleReviewRule | DesignatedReviewerRule) -> tuple[str, ...]:
    return ("browse", *(name for name, on in (("approve", rule.can_approve), ("reject", rule.can_reject)) if on))


def review_rules(policy: DocumentWorkflowPolicy) -> tuple[ReviewRule, ...]:
    """검수 설정을 권한 규칙의 모양으로. 역할의 줄과 사람의 줄을 같은 함수로 견주려고."""
    roles = (ReviewRule(who=Who(roles=(role,)), actions=_review_actions(rule), scope=rule.scope, doc_types=rule.doc_types)
             for role, rule in policy.review.roles.items())
    people = (ReviewRule(who=Who(roles=ALL_ROLES, users=(str(rule.user_id),)), actions=_review_actions(rule),
                         scope="all" if rule.dept_codes == ("*",) else rule.dept_codes, doc_types=rule.doc_types)
              for rule in policy.review.designated_reviewers)
    return (*roles, *people)


def designated_rules_for(policy: DocumentWorkflowPolicy, user_id: UUID | None) -> tuple[DesignatedReviewerRule, ...]:
    if user_id is None:
        return ()
    return tuple(rule for rule in policy.review.designated_reviewers if rule.user_id == user_id)


ReviewAction = Literal["view", "approve", "reject"]


@dataclass(frozen=True)
class UploadDecision:
    allowed: bool
    requires_review: bool = False
    http_status: int = 200
    error_code: str = ""
    message: str = ""
    audit_reason: str | None = None


@dataclass(frozen=True)
class ReviewDecision:
    allowed: bool
    error_code: str = ""
    message: str = ""
    audit_reason: str | None = None


def can_start_upload(policy: DocumentWorkflowPolicy, ctx: AuthContext) -> bool:
    if ctx.principal_type != "user" or ctx.status != "ACTIVE" or ctx.role not in policy.upload.roles:
        return False
    return bool(policy.upload.roles[ctx.role].enabled)


def can_use_upload_mode(policy: DocumentWorkflowPolicy, ctx: AuthContext, mode: str) -> bool:
    return can_start_upload(policy, ctx) and mode in policy.upload.roles[ctx.role].allowed_modes


def evaluate_upload(
    policy: DocumentWorkflowPolicy,
    ctx: AuthContext,
    *,
    mode: str,
    doc_type: str,
    sec_level: str,
    dept_owner: str,
    existing_dept_owner: str | None,
    existing_doc_type: str | None,
    existing_has_pending_review: bool,
    existing_sec_level: str | None = None,
    source_format: str = MARKDOWN,
    review_formats: Collection[str] = (),
) -> UploadDecision:
    """`review_formats`(그때의 설정 `upload_formats.review`)에 든 형식은 역할의 바로 게시 규칙과 관계없이 검수로 보냄."""
    if not can_start_upload(policy, ctx):
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message=NOT_ALLOWED, audit_reason="role_required")
    rule = policy.upload.roles[ctx.role]
    if mode not in rule.allowed_modes:
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message=NOT_ALLOWED, audit_reason="role_required")
    if doc_type not in rule.allowed_doc_types:
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message=NOT_ALLOWED, audit_reason="role_required")
    if mode == "new_version" and existing_doc_type is not None:
        if existing_doc_type not in rule.allowed_doc_types:
            return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                                  message=NOT_ALLOWED, audit_reason="role_required")
        if doc_type != existing_doc_type and ctx.role not in policy.upload.allow_doc_type_change_roles:
            return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                                  message=NOT_ALLOWED, audit_reason="role_required")
    if sec_level not in rule.allowed_security_levels:
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message=NOT_ALLOWED, audit_reason="role_required")
    if mode == "new_version" and existing_sec_level is not None and existing_sec_level not in rule.allowed_security_levels:
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message=NOT_ALLOWED, audit_reason="role_required")
    if policy.upload.non_admin_own_dept_only and ctx.role != "ADMIN":
        own_ok = bool(ctx.dept_code) and dept_owner == ctx.dept_code
        existing_ok = existing_dept_owner is None or existing_dept_owner == ctx.dept_code
        if not (own_ok and (mode != "new_version" or existing_ok)):
            return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                                  message=NOT_ALLOWED, audit_reason="dept_forbidden")
    requires_review = source_format in review_formats or not (
        doc_type in rule.auto_publish_doc_types
        and sec_level in rule.auto_publish_security_levels
        and mode in rule.auto_publish_modes
    )
    if requires_review and policy.upload.block_overwrite_pending_review and existing_has_pending_review:
        return UploadDecision(
            False,
            requires_review=True,
            http_status=409,
            error_code="CONFLICT",
            message="이미 검수 대기 중인 판이 있습니다. 기존 검수 처리 후 다시 올려 주세요.",
            audit_reason=None,
        )
    return UploadDecision(True, requires_review=requires_review)


def evaluate_review(
    policy: DocumentWorkflowPolicy,
    ctx: AuthContext,
    doc: Mapping[str, Any],
    *,
    pending_doc_type: str | None = None,
    uploaded_by: UUID | None,
    action: ReviewAction,
) -> ReviewDecision:
    """`doc` 은 문서의 지금 소관 · 종류 · 등급. `view`(변경점)는 승인이나 반려 가운데 하나라도 할 수 있으면 됨."""
    if ctx.principal_type != "user" or ctx.status != "ACTIVE" or ctx.role is None:
        return ReviewDecision(False, error_code="ROLE_REQUIRED",
                              message=NOT_ALLOWED, audit_reason="role_required")

    wanted = {Action.APPROVE, Action.REJECT} if action == "view" else {action}
    rules = [rule for rule in granted(default_reader(ctx), review_rules(policy)).rules if wanted & set(rule.actions)]
    if not any(covers(rule, ctx, doc) for rule in rules):
        return ReviewDecision(False, error_code="ROLE_REQUIRED",
                              message=NOT_ALLOWED, audit_reason="role_required")
    if pending_doc_type is not None and not any(covers(rule, ctx, {**doc, "doc_type": pending_doc_type}) for rule in rules):
        return ReviewDecision(False, error_code="ROLE_REQUIRED",
                              message=NOT_ALLOWED, audit_reason="role_required")

    # 역할 기반 자기 승인/반려 차단은 지정 검수자 규칙보다 항상 우선 적용(중복 권한 우회 방지).
    is_self = uploaded_by is not None and ctx.user_id is not None and uploaded_by == ctx.user_id
    if action == "approve" and is_self and ctx.role in policy.review.block_self_approval_roles:
        return ReviewDecision(False, error_code="ROLE_REQUIRED",
                              message="본인이 올린 문서는 직접 승인할 수 없습니다.", audit_reason="self_approval_blocked")
    if action == "reject" and is_self and ctx.role in policy.review.block_self_reject_roles:
        return ReviewDecision(False, error_code="ROLE_REQUIRED",
                              message="본인이 올린 문서는 직접 반려할 수 없습니다.", audit_reason="self_reject_blocked")
    return ReviewDecision(True)


def capabilities_for(policy: DocumentWorkflowPolicy, ctx: AuthContext) -> dict[str, Any]:
    if ctx.principal_type != "user" or ctx.status != "ACTIVE" or ctx.role not in policy.upload.roles:
        return {
            "can_upload": False,
            "allowed_doc_types": [],
            "allowed_security_levels": [],
            "allowed_modes": [],
            "own_dept_only": True,
            "always_requires_review": True,
            "auto_publish_doc_types": [],
            "can_review": False,
            "is_designated_reviewer": False,
            "can_self_approve": False,
        }
    rule = policy.upload.roles[ctx.role]
    can_upload = bool(rule.enabled)
    can_auto_publish = can_upload and bool(
        (set(rule.allowed_doc_types) & set(rule.auto_publish_doc_types))
        and (set(rule.allowed_security_levels) & set(rule.auto_publish_security_levels))
        and (set(rule.allowed_modes) & set(rule.auto_publish_modes))
    )
    can_review = bool(granted(default_reader(ctx), review_rules(policy)).rules)  # 검수 화면의 입구와 같은 판정
    return {
        "can_upload": can_upload,
        "allowed_doc_types": list(rule.allowed_doc_types) if can_upload else [],
        "allowed_security_levels": list(rule.allowed_security_levels) if can_upload else [],
        "allowed_modes": list(rule.allowed_modes) if can_upload else [],
        "own_dept_only": bool(policy.upload.non_admin_own_dept_only and ctx.role != "ADMIN"),
        "always_requires_review": not can_auto_publish,
        "auto_publish_doc_types": list(rule.auto_publish_doc_types) if can_upload else [],
        "can_review": can_review,
        "is_designated_reviewer": bool(designated_rules_for(policy, ctx.user_id)),
        "can_self_approve": can_review and ctx.role not in policy.review.block_self_approval_roles,
    }


def check_access(
    ctx: AuthContext,
    mode: str,
    meta: dict[str, Any],
    existing: DocInfo | None,
    policy: DocumentWorkflowPolicy,
    source_format: str,
    review_formats: Collection[str],  # 늘 검수로 보낼 형식
) -> tuple[bool, dict[str, Any]]:
    rule = policy.upload.roles[ctx.role]
    if mode == "new":
        if meta["doc_type"] not in rule.allowed_doc_types:
            raise ingestion._UploadDenied(403, "ROLE_REQUIRED", NOT_ALLOWED, "role_required")
        if security_level(meta) not in rule.allowed_security_levels:
            raise ingestion._UploadDenied(403, "ROLE_REQUIRED", NOT_ALLOWED, "role_required")
        if existing:
            raise ApiError(409, "CONFLICT", "이미 있는 문서 ID 입니다.")
    if mode == "new_version" and not ingestion._can_see(default_reader(ctx), existing):
        reason = denial_reason(existing.security_level) if existing else "not_found"
        raise ingestion._UploadDenied(404, "NOT_FOUND", "없는 문서입니다.", reason)
    if mode == "new_version" and existing is not None and meta.get("security_level") in (None, ""):
        eff_sec_level = existing.security_level
    else:
        eff_sec_level = security_level(meta)
    # new_version 에서는 기존 문서의 소관·유형·등급 권한을 먼저 확인한 뒤(타 부서/허용 밖 유형 → 403),
    # 본인 소관 문서의 소관 부서·ACL 변경 시도만 422(DATA:DEPT_OWNER_CHANGED / DATA:ACL_CHANGED)로 돌려줌.
    decision = evaluate_upload(
        policy,
        ctx,
        mode=mode,
        doc_type=meta["doc_type"],
        sec_level=eff_sec_level,
        dept_owner=existing.dept_owner if mode == "new_version" and existing is not None else meta["dept_owner"],
        existing_dept_owner=existing.dept_owner if existing else None,
        existing_doc_type=existing.doc_type if existing else None,
        existing_sec_level=existing.security_level if existing else None,
        existing_has_pending_review=existing.has_pending_review if existing else False,
        source_format=source_format,
        review_formats=review_formats,
    )
    if not decision.allowed and decision.http_status == 403:
        raise ingestion._UploadDenied(403, decision.error_code, decision.message, decision.audit_reason or "role_required")
    if mode == "new_version" and existing is not None:
        changed = []  # 관리자도. 소관 부서(15차 2절 3번) · 열람 값(16차 4절 #8)은 관리 화면에서 먼저 바꿈
        if meta["dept_owner"] != existing.dept_owner:
            changed.append("DATA:DEPT_OWNER_CHANGED")
        level = meta.get("security_level")  # 적지 않은 등급은 문서 값을 이어받음(워커가 문서 값으로 씀)
        if set(meta["allowed_depts"]) != set(existing.allowed_depts) or (
            level not in (None, "") and str(level) != existing.security_level
        ):
            changed.append("DATA:ACL_CHANGED")
        if changed:  # 소관 부서만이면 전과 같은 문구
            what = "·".join({"DATA:DEPT_OWNER_CHANGED": "소관 부서", "DATA:ACL_CHANGED": "열람 값"}[c] for c in changed)
            raise invalid(changed, f"{what}{'를' if what.endswith('부서') else '을'} 바꾸려면 관리 화면에서 먼저 바꾼 뒤 올립니다.")
    if not decision.allowed:
        raise ApiError(decision.http_status, decision.error_code, decision.message)
    return decision.requires_review, {"security_level": eff_sec_level, "allowed_depts": list(meta["allowed_depts"])}
