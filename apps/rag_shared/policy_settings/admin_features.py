"""옛 설정 `admin_features` 의 모양. 저장된 줄을 새 설정 `feature_permissions` 로 바꿔 읽을 때만 쓴다(`feature_permissions.from_admin_features`)."""
from typing import Literal

from pydantic import model_validator

from rag_shared.policy import ADMIN
from rag_shared.policy.who import PolicyModel, ScopeWord, RoleName, check_unique


class AdminOnlyRoles(PolicyModel):
    roles: tuple[Literal[ADMIN], ...] = (ADMIN,)

    @model_validator(mode="after")
    def check_roles(self):
        check_unique(self.roles, "roles")
        return self


class AnyRoles(PolicyModel):
    roles: tuple[RoleName, ...] = (ADMIN,)

    @model_validator(mode="after")
    def check_roles(self):
        check_unique(self.roles, "roles")
        return self


class ScopeRule(PolicyModel):
    scope: ScopeWord


class FeedbackReview(PolicyModel):
    roles: dict[RoleName, ScopeRule] = {ADMIN: ScopeRule(scope="all"), "DEPT_MANAGER": ScopeRule(scope="own_dept")}


class AdminFeatures(PolicyModel):
    audit_logs: AdminOnlyRoles = AdminOnlyRoles()
    ontology: AdminOnlyRoles = AdminOnlyRoles()
    feedback_review: FeedbackReview = FeedbackReview()
    golden_export: AnyRoles = AnyRoles()
