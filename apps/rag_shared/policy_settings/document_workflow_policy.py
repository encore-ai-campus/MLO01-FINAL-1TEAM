"""회사가 저장해 둔 옛 설정 `document_workflow_policy` 의 모양: 역할마다 한 줄인 올리기 규칙과 검수 규칙.

`upload_review_permissions` 로 옮겼고, 여기서는 옛 행을 읽기만 한다.
"""
from typing import Literal, get_args
from uuid import UUID

from pydantic import StrictBool, model_validator

from rag_shared.policy.who import DocType, PolicyModel, ScopeWord, SecurityLevel, check_unique
from rag_shared.source_check import DEPT_CODE_MAX, DOC_TYPES, SECURITY_LEVELS

OldRole = Literal["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]  # 역할이 넷뿐이던 때의 이름. 새 역할은 받지 않음
ALL_ROLES = get_args(OldRole)
UPLOAD_MODES = ("new", "new_version")
UploadMode = Literal["new", "new_version"]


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
            check_unique(getattr(self, name), name)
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
    allow_doc_type_change_roles: tuple[OldRole, ...] = ("ADMIN",)
    block_overwrite_pending_review: StrictBool = True
    roles: dict[OldRole, RoleUploadRule]

    @model_validator(mode="after")
    def check_roles(self):
        check_unique(self.allow_doc_type_change_roles, "allow_doc_type_change_roles")
        if set(self.roles) != set(ALL_ROLES):
            raise ValueError("upload.roles must define all four roles")
        return self


class RoleReviewRule(PolicyModel):
    scope: ScopeWord
    doc_types: tuple[DocType, ...]
    can_approve: StrictBool
    can_reject: StrictBool

    @model_validator(mode="after")
    def check_rule(self):
        if not self.doc_types:
            raise ValueError("review role doc_types must not be empty")
        check_unique(self.doc_types, "doc_types")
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
        check_unique(self.dept_codes, "dept_codes")
        if "*" in self.dept_codes and len(self.dept_codes) > 1:
            raise ValueError("designated_reviewers.dept_codes cannot mix '*' with specific dept codes")
        if not self.doc_types:
            raise ValueError("designated_reviewers.doc_types must not be empty")
        check_unique(self.doc_types, "doc_types")
        if not (self.can_approve or self.can_reject):
            raise ValueError("designated_reviewers rule must allow approve or reject")
        return self


class ReviewPolicy(PolicyModel):
    block_self_approval_roles: tuple[OldRole, ...] = ("DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
    block_self_reject_roles: tuple[OldRole, ...] = ()
    roles: dict[OldRole, RoleReviewRule]
    designated_reviewers: tuple[DesignatedReviewerRule, ...] = ()

    @model_validator(mode="after")
    def check_roles(self):
        check_unique(self.block_self_approval_roles, "block_self_approval_roles")
        check_unique(self.block_self_reject_roles, "block_self_reject_roles")
        if not set(self.roles) <= set(ALL_ROLES):
            raise ValueError("review.roles contains unknown role")
        return self


class DocumentWorkflowPolicy(PolicyModel):
    upload: UploadPolicy
    review: ReviewPolicy
