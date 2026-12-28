"""`system_setting('admin_features')` — 관리 기능의 역할(정책 설정화 계획 1.2).

감사 조회 · 사전 편집은 행 거르기가 없어 `ADMIN` 의 부분집합만(빼서 끄기만), 신고 검수 `scope: all` 은 `ADMIN` 만 받는다(① 을 넓히는 값 거부).
"""
from typing import Literal

from pydantic import model_validator

from rag_shared.policy import ADMIN
from rag_shared.workflow_policy import PolicyModel, ReviewScope, RoleName, _check_unique


class AdminOnlyRoles(PolicyModel):
    roles: tuple[Literal[ADMIN], ...] = (ADMIN,)

    @model_validator(mode="after")
    def check_roles(self):
        _check_unique(self.roles, "roles")
        return self


class AnyRoles(PolicyModel):
    roles: tuple[RoleName, ...] = (ADMIN,)

    @model_validator(mode="after")
    def check_roles(self):
        _check_unique(self.roles, "roles")
        return self


class ScopeRule(PolicyModel):
    scope: ReviewScope


class FeedbackReview(PolicyModel):
    roles: dict[RoleName, ScopeRule] = {ADMIN: ScopeRule(scope="all"), "DEPT_MANAGER": ScopeRule(scope="own_dept")}

    @model_validator(mode="after")
    def check_roles(self):
        if any(rule.scope == "all" and role != ADMIN for role, rule in self.roles.items()):
            raise ValueError("feedback_review scope 'all' is only for ADMIN")
        return self


class AdminFeatures(PolicyModel):
    audit_logs: AdminOnlyRoles = AdminOnlyRoles()
    ontology: AdminOnlyRoles = AdminOnlyRoles()
    feedback_review: FeedbackReview = FeedbackReview()
    golden_export: AnyRoles = AnyRoles()
