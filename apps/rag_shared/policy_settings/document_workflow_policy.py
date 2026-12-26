"""회사가 저장해 둔 `system_setting('document_workflow_policy')` 의 모양: 역할마다 한 줄인 올리기 규칙과 검수 규칙."""
from functools import cached_property
from typing import Literal
from uuid import UUID

from pydantic import StrictBool, model_validator

from rag_shared.policy.permission import ALL_ROLES, DocType, PolicyModel, RoleName, Rule, ScopeWord, SecurityLevel, Who, _check_unique
from rag_shared.source_check import DEPT_CODE_MAX, DOC_TYPES, SECURITY_LEVELS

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
    scope: ScopeWord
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


class ReviewRule(Rule):
    actions: tuple[Literal["browse", "approve", "reject"], ...]
    scope: Literal["all", "own_dept"] | tuple[str, ...]  # 이 설정은 부서 이름을 가리지 않고 받아 왔음


def _review_actions(rule: RoleReviewRule | DesignatedReviewerRule) -> tuple[str, ...]:
    return ("browse", *(name for name, on in (("approve", rule.can_approve), ("reject", rule.can_reject)) if on))


class DocumentWorkflowPolicy(PolicyModel):
    upload: UploadPolicy
    review: ReviewPolicy

    @cached_property
    def review_rules(self) -> tuple[ReviewRule, ...]:
        """검수 설정을 권한 규칙의 모양으로. 역할의 줄과 사람의 줄을 같은 함수로 견주려고."""
        roles = (ReviewRule(who=Who(roles=(role,)), actions=_review_actions(rule), scope=rule.scope, doc_types=rule.doc_types)
                 for role, rule in self.review.roles.items())
        people = (ReviewRule(who=Who(roles=ALL_ROLES, users=(str(rule.user_id),)), actions=_review_actions(rule),
                             scope="all" if rule.dept_codes == ("*",) else rule.dept_codes, doc_types=rule.doc_types)
                  for rule in self.review.designated_reviewers)
        return (*roles, *people)

    def designated_rules_for(self, user_id: UUID | None) -> tuple[DesignatedReviewerRule, ...]:
        if user_id is None:
            return ()
        return tuple(rule for rule in self.review.designated_reviewers if rule.user_id == user_id)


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
