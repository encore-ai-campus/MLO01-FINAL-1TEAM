"""`system_setting('admin_features')` — 관리 기능의 역할(정책 설정화 계획 1.2).

감사 조회 · 사전 편집은 행 거르기가 없어 `ADMIN` 의 부분집합만(빼서 끄기만) 받는다. 신고 검수의 `scope: all` 은 어느 역할이나 받는다:
못 여는 인용과 답변은 사람마다 가려져 A급이 열리지 않는다. 전사 관리자는 적지 않아도 모두 된다.
"""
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
