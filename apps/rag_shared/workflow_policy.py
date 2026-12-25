"""공용 문서 작성 · 검수 워크플로우 정책 모델 및 평가 함수(APP · PIPE · UI 단일 기준).

값은 DB `system_setting('document_workflow_policy')`(판은 그 행의 `version` 열 하나), 행이 없으면 `DEFAULT_WORKFLOW_POLICY`.
"""
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from rag_shared.auth_context import AuthContext, pin_settings_snapshot
from rag_shared.source_check import DEPT_CODE_MAX, DOC_TYPES, SECURITY_LEVELS
from rag_shared.upload_formats import MARKDOWN

ALL_ROLES = ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
UPLOAD_MODES = ("new", "new_version")
REVIEW_REASONS = ("low_confidence", "sensitive_dept", "manual_review")

RoleName = Literal["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]
DocType = Literal["official_policy", "standard_template", "ojt_guide", "benchmark_reference"]
SecurityLevel = Literal["A", "B", "C", "D"]
UploadMode = Literal["new", "new_version"]
ReviewScope = Literal["all", "own_dept"]
ReviewAction = Literal["view", "approve", "reject"]


def _check_unique(values: tuple[str, ...], field: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{field} must not contain duplicate values")


class PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class RoleUploadRule(PolicyModel):
    enabled: StrictBool
    allowed_doc_types: tuple[DocType, ...] = ()
    allowed_security_levels: tuple[SecurityLevel, ...] = ()
    allowed_modes: tuple[UploadMode, ...] = ()
    auto_publish_doc_types: tuple[DocType, ...] = ()
    auto_publish_security_levels: tuple[SecurityLevel, ...] = ()
    auto_publish_modes: tuple[UploadMode, ...] = ()

    @model_validator(mode="after")
    def check_rule(self):
        for name in (
            "allowed_doc_types", "allowed_security_levels", "allowed_modes",
            "auto_publish_doc_types", "auto_publish_security_levels", "auto_publish_modes",
        ):
            _check_unique(getattr(self, name), name)
        if not set(self.allowed_doc_types) <= set(DOC_TYPES):
            raise ValueError("allowed_doc_types contains unknown doc_type")
        if not set(self.allowed_security_levels) <= set(SECURITY_LEVELS):
            raise ValueError("allowed_security_levels contains unknown security_level")
        if not set(self.allowed_modes) <= set(UPLOAD_MODES):
            raise ValueError("allowed_modes contains unknown mode")
        if not self.enabled and (
            self.auto_publish_doc_types or self.auto_publish_security_levels or self.auto_publish_modes
        ):
            raise ValueError("disabled upload role must not define auto_publish rules")
        if not set(self.auto_publish_doc_types) <= set(self.allowed_doc_types):
            raise ValueError("auto_publish_doc_types must be a subset of allowed_doc_types")
        if not set(self.auto_publish_security_levels) <= set(self.allowed_security_levels):
            raise ValueError("auto_publish_security_levels must be a subset of allowed_security_levels")
        if not set(self.auto_publish_modes) <= set(self.allowed_modes):
            raise ValueError("auto_publish_modes must be a subset of allowed_modes")
        return self


class UploadPolicy(PolicyModel):
    non_admin_own_dept_only: StrictBool = True
    allow_doc_type_change_roles: tuple[RoleName, ...] = ("ADMIN",)
    block_overwrite_pending_review: StrictBool = True
    roles: dict[RoleName, RoleUploadRule]

    @model_validator(mode="after")
    def check_roles(self):
        _check_unique(self.allow_doc_type_change_roles, "allow_doc_type_change_roles")
        if set(self.roles) != set(ALL_ROLES):
            raise ValueError("upload.roles must define all four roles")
        return self


class RoleReviewRule(PolicyModel):
    scope: ReviewScope
    doc_types: tuple[DocType, ...]
    can_approve: StrictBool
    can_reject: StrictBool

    @model_validator(mode="after")
    def check_rule(self):
        if not self.doc_types:
            raise ValueError("review role doc_types must not be empty")
        _check_unique(self.doc_types, "doc_types")
        if not (self.can_approve or self.can_reject):
            raise ValueError("review role must allow approve or reject")
        return self


class DesignatedReviewerRule(PolicyModel):
    user_id: UUID
    dept_codes: tuple[str, ...]
    doc_types: tuple[DocType, ...]
    can_approve: StrictBool
    can_reject: StrictBool

    @model_validator(mode="after")
    def check_rule(self):
        if not self.dept_codes:
            raise ValueError("designated_reviewers.dept_codes must not be empty")
        for code in self.dept_codes:
            if not isinstance(code, str) or not code or code != code.strip():
                raise ValueError("designated_reviewers.dept_codes entries must be non-blank trimmed strings")
            if len(code) > DEPT_CODE_MAX or "\x00" in code:
                raise ValueError(f"designated_reviewers.dept_codes entries must be 1-{DEPT_CODE_MAX} characters without NUL")
        _check_unique(self.dept_codes, "dept_codes")
        if "*" in self.dept_codes and len(self.dept_codes) > 1:
            raise ValueError("designated_reviewers.dept_codes cannot mix '*' with specific dept codes")
        if not self.doc_types:
            raise ValueError("designated_reviewers.doc_types must not be empty")
        _check_unique(self.doc_types, "doc_types")
        if not (self.can_approve or self.can_reject):
            raise ValueError("designated_reviewers rule must allow approve or reject")
        return self


class ReviewPolicy(PolicyModel):
    block_self_approval_roles: tuple[RoleName, ...] = ("DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
    block_self_reject_roles: tuple[RoleName, ...] = ()
    roles: dict[RoleName, RoleReviewRule]
    designated_reviewers: tuple[DesignatedReviewerRule, ...] = ()

    @model_validator(mode="after")
    def check_roles(self):
        _check_unique(self.block_self_approval_roles, "block_self_approval_roles")
        _check_unique(self.block_self_reject_roles, "block_self_reject_roles")
        if not set(self.roles) <= set(ALL_ROLES):
            raise ValueError("review.roles contains unknown role")
        return self


class DocumentWorkflowPolicy(PolicyModel):
    upload: UploadPolicy
    review: ReviewPolicy

    def designated_rules_for(self, user_id: UUID | None) -> tuple[DesignatedReviewerRule, ...]:
        if user_id is None:
            return ()
        return tuple(rule for rule in self.review.designated_reviewers if rule.user_id == user_id)

    def has_any_review_access(self, ctx: AuthContext) -> bool:
        if ctx.principal_type != "user" or ctx.status != "ACTIVE" or ctx.role is None:
            return False
        role_rule = self.review.roles.get(ctx.role)
        if role_rule is not None and (role_rule.can_approve or role_rule.can_reject):
            return True
        return bool(self.designated_rules_for(ctx.user_id))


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


_ALL_DOC_TYPES = ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"]
_STAFF_UPLOAD = {"enabled": True, "allowed_doc_types": ["ojt_guide", "standard_template", "benchmark_reference"],
                 "allowed_security_levels": ["B", "C"], "allowed_modes": ["new", "new_version"]}
_FULL_REVIEW = {"doc_types": _ALL_DOC_TYPES, "can_approve": True, "can_reject": True}
# 회사가 안 바꿨을 때의 값(옛 document_workflow_policy.yaml 과 같은 내용, test_workflow_policy 가 대조)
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


def request_workflow_policy(request) -> DocumentWorkflowPolicy:
    """요청에 고정한 설정 스냅샷의 값(APP · PIPE 공용, 계획 0.2: 한 요청 안에서는 한 판).
    `app.state.workflow_policy` 는 시험 통로(`create_app(workflow_policy=)`)라 있으면 스냅샷의 값을 덮음."""
    override = getattr(request.app.state, "workflow_policy", None)
    if override is not None:
        return override
    snap = pin_settings_snapshot(request)
    # 스냅샷 없는 앱은 lifespan 을 건너뛴 시험뿐(APP · PIPE 는 스냅샷을 못 읽으면 뜨지 않음) — 부서 맵의 app.state 대체와 같은 꼴
    return snap.document_workflow_policy if snap is not None else DEFAULT_WORKFLOW_POLICY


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
    """`review_formats`(설정 `upload_formats.review`)에 든 형식은 역할의 바로 게시 규칙과 관계없이 검수로 보냄."""
    if not can_start_upload(policy, ctx):
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message="문서 업로드 권한이 없습니다.", audit_reason="role_required")
    rule = policy.upload.roles[ctx.role]
    if mode not in rule.allowed_modes:
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message="이 역할은 해당 업로드 방식을 사용할 수 없습니다.", audit_reason="role_required")
    if doc_type not in rule.allowed_doc_types:
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message="이 역할은 해당 문서 유형을 업로드할 수 없습니다.", audit_reason="role_required")
    if mode == "new_version" and existing_doc_type is not None:
        if existing_doc_type not in rule.allowed_doc_types:
            return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                                  message="기존 문서 유형에 대한 개정 권한이 없습니다.", audit_reason="role_required")
        if doc_type != existing_doc_type and ctx.role not in policy.upload.allow_doc_type_change_roles:
            return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                                  message="문서 유형 변경 권한이 없습니다.", audit_reason="role_required")
    if sec_level not in rule.allowed_security_levels:
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message="이 역할은 해당 보안 등급을 지정할 수 없습니다.", audit_reason="role_required")
    if mode == "new_version" and existing_sec_level is not None and existing_sec_level not in rule.allowed_security_levels:
        return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                              message="기존 문서의 보안 등급에 대한 개정 권한이 없습니다.", audit_reason="role_required")
    if policy.upload.non_admin_own_dept_only and ctx.role != "ADMIN":
        own_ok = bool(ctx.dept_code) and dept_owner == ctx.dept_code
        existing_ok = existing_dept_owner is None or existing_dept_owner == ctx.dept_code
        if not (own_ok and (mode != "new_version" or existing_ok)):
            return UploadDecision(False, http_status=403, error_code="ROLE_REQUIRED",
                                  message="본인 부서 소관 문서만 업로드할 수 있습니다.", audit_reason="dept_forbidden")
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


def _action_ok(can_approve: bool, can_reject: bool, action: ReviewAction) -> bool:
    if action == "approve":
        return can_approve
    if action == "reject":
        return can_reject
    return can_approve or can_reject


def evaluate_review(
    policy: DocumentWorkflowPolicy,
    ctx: AuthContext,
    *,
    doc_dept_owner: str,
    doc_type: str,
    pending_doc_type: str | None = None,
    uploaded_by: UUID | None,
    action: ReviewAction,
) -> ReviewDecision:
    if ctx.principal_type != "user" or ctx.status != "ACTIVE" or ctx.role is None:
        return ReviewDecision(False, error_code="ROLE_REQUIRED",
                              message="문서 검수 권한이 없습니다.", audit_reason="role_required")

    role_rule = policy.review.roles.get(ctx.role)
    designated_rules = policy.designated_rules_for(ctx.user_id)

    def _matches(target_doc_type: str) -> bool:
        if role_rule is not None and _action_ok(role_rule.can_approve, role_rule.can_reject, action):
            scope_ok = role_rule.scope == "all" or (
                role_rule.scope == "own_dept" and bool(ctx.dept_code) and doc_dept_owner == ctx.dept_code
            )
            if scope_ok and target_doc_type in role_rule.doc_types:
                return True
        for rule in designated_rules:
            if not _action_ok(rule.can_approve, rule.can_reject, action):
                continue
            dept_ok = "*" in rule.dept_codes or doc_dept_owner in rule.dept_codes
            if dept_ok and target_doc_type in rule.doc_types:
                return True
        return False

    if not _matches(doc_type):
        return ReviewDecision(False, error_code="ROLE_REQUIRED",
                              message="이 문서의 검수 권한이 없습니다.", audit_reason="role_required")
    if action in ("view", "approve", "reject") and pending_doc_type is not None and pending_doc_type != doc_type:
        if not _matches(pending_doc_type):
            return ReviewDecision(False, error_code="ROLE_REQUIRED",
                                  message="개정 판의 문서 유형에 대한 검수 권한이 없습니다.", audit_reason="role_required")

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
    can_review = policy.has_any_review_access(ctx)
    return {
        "can_upload": can_upload,
        "allowed_doc_types": list(rule.allowed_doc_types) if can_upload else [],
        "allowed_security_levels": list(rule.allowed_security_levels) if can_upload else [],
        "allowed_modes": list(rule.allowed_modes) if can_upload else [],
        "own_dept_only": bool(policy.upload.non_admin_own_dept_only and ctx.role != "ADMIN"),
        "always_requires_review": not can_auto_publish,
        "auto_publish_doc_types": list(rule.auto_publish_doc_types) if can_upload else [],
        "can_review": can_review,
        "is_designated_reviewer": bool(policy.designated_rules_for(ctx.user_id)),
        "can_self_approve": can_review and ctx.role not in policy.review.block_self_approval_roles,
    }
