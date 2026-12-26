"""누가 누구의 역할을 바꿀 수 있는지. 앞의 역할과 뒤의 역할이 둘 다 `roles` 에 있어야 한다.

- `*` 는 다른 부서 A급이 열리는 역할을 뺀 모두라, 회사가 만든 역할을 따로 적지 않아도 된다. 그런 역할은 이름으로 적어도 듣지 않고, 전사 관리자만 주고 거둔다.
- 규칙이 0줄이면 전사 관리자만 바꾼다. 전사 관리자가 한 명도 없을 때 시스템 관리자가 한 명을 정하는 길은 이 설정과 상관없이 열린다.
"""
from typing import Annotated, Literal

from pydantic import AfterValidator

from rag_shared.auth_context import AuthContext
from rag_shared.policy.who import ANY, PolicyModel, RoleName, Who, has_role, listed, who_is
from rag_shared.policy_settings.roles import RolesPolicy


class AccountRule(PolicyModel):
    who: Who
    roles: Annotated[tuple[Literal["*"] | RoleName, ...], AfterValidator(listed)]


class AccountPermissions(PolicyModel):
    rules: tuple[AccountRule, ...]

    def changeable(self, ctx: AuthContext, roles: RolesPolicy) -> frozenset[str]:
        """이 사람이 주고 거둘 수 있는 역할."""
        if has_role(ctx):
            return frozenset(roles.roles)
        shared = {key for key in roles.roles if not roles.opens_other_depts(key)}
        lines = [rule.roles for rule in self.rules if who_is(rule.who, ctx)]
        return frozenset(shared if ANY in lines else shared & {role for line in lines for role in line})


# 회사가 안 바꿨을 때: 시스템 관리자(25차 36줄)와 인사팀장. 인사팀장이 부서 관리자까지 임명하는 것은 12-27 사용자 결정(22차 153줄은 사원 · 신입까지)
DEFAULT_ACCOUNT_PERMISSIONS = AccountPermissions.model_validate({"rules": [
    {"who": {"roles": ["ADMIN"]}, "roles": ["*"]},
    {"who": {"roles": ["DEPT_MANAGER"], "depts": ["HR"]}, "roles": ["EMPLOYEE", "NEW_HIRE", "DEPT_MANAGER"]},
]})
