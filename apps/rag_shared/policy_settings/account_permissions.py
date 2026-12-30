"""누가 누구의 역할을 바꿀 수 있는지. 앞의 역할과 뒤의 역할이 둘 다 `roles` 에 있어야 한다.

- 다른 부서 A급이 열리는 역할은 전사 관리자만 주고 거둔다. A급이 걸린 일(`can`)이 든 역할은 그 일이 모두 자기에게도 있는 사람만 주고 거둔다: 안 그러면 동료에게 준 일로
  남의 부서 A급이 열린다.
- `*` 는 그 사람이 주고 거둘 수 있는 역할 모두라, 회사가 만든 역할을 따로 적지 않아도 된다. 그 밖의 역할은 이름으로 적어도 듣지 않는다.
- 규칙이 0줄이면 전사 관리자만 바꾼다. 전사 관리자 계정이 하나도 없을 때(상태와 관계없이) 시스템 관리자가 한 명을 정하는 길은 이 설정과 상관없이 열린다.
"""
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import AfterValidator

from rag_shared.auth_context import AuthContext
from rag_shared.policy import ADMIN
from rag_shared.policy.who import ANY, COMPANY_ADMIN, PolicyModel, RoleName, Who, has_role, listed, who_is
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
        mine = roles.abilities(ctx)
        shared = {key for key, role in roles.roles.items() if not roles.opens_other_depts(key) and mine.issuperset(role.can)}
        lines = [rule.roles for rule in self.rules if who_is(rule.who, ctx)]
        return frozenset(shared if ANY in lines else shared & {role for line in lines for role in line})


SOLE_HOLDERS = (COMPANY_ADMIN, ADMIN)  # 마지막 한 사람의 역할은 바꾸지 못함: 고칠 사람이 아무도 남지 않음


@dataclass(frozen=True)
class Reach:
    """한 사람이 바꿀 수 있는 역할."""
    shared: frozenset[str]  # 앞의 역할도 뒤의 역할도 될 수 있음
    everyone: bool = False  # 전사 관리자: 앞의 역할을 가리지 않음. 설정에서 빠진 역할에 남은 사람도 찾고 바꿈
    first: frozenset[str] = frozenset()  # 첫 전사 관리자로 올릴 수 있는 앞의 역할. 전사 관리자 계정이 있으면 비어 있음

    @property
    def take(self) -> frozenset[str]:
        return self.shared | self.first

    @property
    def give(self) -> frozenset[str]:
        return self.shared | {COMPANY_ADMIN} if self.first else self.shared

    def allows(self, before: str, after: str) -> bool:
        """앞뒤가 모두 허락된 것이어야 함: 앞을 안 보면 시스템 관리자가 전사 관리자를 사원으로 내리고 새로 정할 수 있음."""
        if self.everyone or {before, after} <= self.shared:
            return True
        return after == COMPANY_ADMIN and before in self.first


NOBODY = Reach(frozenset())


def reach(ctx: AuthContext, roles: RolesPolicy, rules: AccountPermissions, *, chiefs: int) -> Reach:
    """`chiefs` 는 상태와 관계없이 센 전사 관리자 계정의 수. 0일 때만 시스템 관리자가 한 명을 정함(12-26 사용자): 처음 설치 때 필요하고, 규칙이 0줄이어도 열림."""
    shared = rules.changeable(ctx, roles)
    alone = chiefs == 0 and has_role(ctx, (ADMIN,))
    return Reach(shared, has_role(ctx), frozenset(key for key in roles.roles if not roles.opens_other_depts(key)) if alone else frozenset())


def changes_any(ctx: AuthContext, roles: RolesPolicy, rules: AccountPermissions) -> bool:
    """설정만으로 보아 바꿀 수 있는 역할이 하나라도 있는지. 전사 관리자 계정이 없을 때만 열리는 길은 열린 것으로 치고, 정확한 판정은 DB 를 읽는 쪽이 함."""
    return bool(reach(ctx, roles, rules, chiefs=0).take)


# 회사가 안 바꿨을 때: 시스템 관리자(25차 36줄)와 인사팀장. 인사팀장이 부서 관리자까지 임명하는 것은 12-27 사용자 결정(22차 153줄은 사원 · 신입까지)
DEFAULT_ACCOUNT_PERMISSIONS = AccountPermissions.model_validate({"rules": [
    {"who": {"roles": ["ADMIN"]}, "roles": ["*"]},
    {"who": {"roles": ["DEPT_MANAGER"], "depts": ["HR"]}, "roles": ["EMPLOYEE", "NEW_HIRE", "DEPT_MANAGER"]},
]})
