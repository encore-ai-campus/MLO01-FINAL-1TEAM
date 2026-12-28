"""누가 누구의 계정에 무슨 일을 하는지: 역할 바꾸기 · 이용 종료일 · 되살리기 · 바로 끄기(23차 75줄), 겸직 부서 · 한시 열람(23차 120줄). 역할을 바꿀 때는 앞의 역할과 뒤의 역할이 둘 다 `roles` 에 있어야 한다.

- 다른 부서 A급이 열리는 역할의 계정은 모든 일을 전사 관리자만 한다: 되살리는 것은 그 역할을 다시 주는 것과 같다. A급이 걸린 일(`can`)이 든 역할은 그 일이 모두 자기에게도 있는 사람만
  다룬다: 안 그러면 동료에게 준 일로 남의 부서 A급이 열린다.
- 겸직으로 다른 부서 A급이 새로 열리거나 더 오래 열리는 바꾸기는 이 설정이 허락해도 `roles` 의 일 `open_extra_a` 가 있는 사람만 한다(`RolesPolicy.opened_by_extra`). 기본은 전사 관리자뿐이다.
- `*` 는 그 사람이 다룰 수 있는 역할 모두라, 회사가 만든 역할을 따로 적지 않아도 된다. 그 밖의 역할은 이름으로 적어도 듣지 않는다.
- `actions` 를 적지 않은 줄은 역할 바꾸기다: 이 칸이 생기기 전에 저장한 줄이 새 일을 열지 않는다.
- 규칙이 0줄이면 전사 관리자만 한다. 전사 관리자가 한 명도 없을 때 시스템 관리자가 한 명을 정하는 길은 이 설정과 상관없이 열린다.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal, get_args

from pydantic import AfterValidator, model_serializer

from rag_shared.auth_context import AuthContext
from rag_shared.policy import ADMIN
from rag_shared.policy.who import ANY, COMPANY_ADMIN, PolicyModel, RoleName, Who, has_role, listed, who_is
from rag_shared.policy_settings.roles import RolesPolicy


AccountAction = Literal["change_role", "set_end_date", "reactivate", "deactivate", "set_extra_depts", "grant_dept"]  # grant_dept 는 주기와 거두기(25차 39줄이 한 사람에게 맡김)
CHANGE_ROLE, SET_END_DATE, REACTIVATE, DEACTIVATE, SET_EXTRA_DEPTS, GRANT_DEPT = ACTIONS = get_args(AccountAction)


class AccountRule(PolicyModel):
    who: Who
    roles: Annotated[tuple[Literal["*"] | RoleName, ...], AfterValidator(listed)]
    actions: Annotated[tuple[AccountAction, ...], AfterValidator(listed)] = (CHANGE_ROLE,)

    @model_serializer(mode="wrap")
    def _written_only(self, dump):
        """기본값과 같은 `actions` 는 저장할 값에 적지 않음: 이 칸을 모르는 옛 APP 은 적힌 줄을 거부하고, 되돌리기 SQL 도 멈춤."""
        written = dump(self)
        if self.actions == (CHANGE_ROLE,):
            written.pop("actions", None)
        return written


class AccountPermissions(PolicyModel):
    rules: tuple[AccountRule, ...]

    def changeable(self, ctx: AuthContext, roles: RolesPolicy, action: AccountAction) -> frozenset[str]:
        """이 사람이 그 일을 할 수 있는 계정의 역할."""
        if has_role(ctx):
            return frozenset(roles.roles)
        mine = roles.abilities(ctx)
        shared = {key for key, role in roles.roles.items() if not roles.opens_other_depts(key) and mine.issuperset(role.can)}
        lines = [rule.roles for rule in self.rules if action in rule.actions and who_is(rule.who, ctx)]
        return frozenset(shared if ANY in lines else shared & {role for line in lines for role in line})


SOLE_HOLDERS = (COMPANY_ADMIN, ADMIN)  # 마지막 한 사람의 역할은 바꾸지 못함: 고칠 사람이 아무도 남지 않음


@dataclass(frozen=True)
class Reach:
    """한 사람이 할 수 있는 일마다 어느 역할의 계정인지."""
    by_action: Mapping[AccountAction, frozenset[str]]
    everyone: bool = False  # 전사 관리자: 역할을 가리지 않음. 설정에서 빠진 역할에 남은 사람도 찾고 바꿈
    first: frozenset[str] = frozenset()  # 첫 전사 관리자로 올릴 수 있는 앞의 역할. 전사 관리자가 있으면 비어 있음
    opens_extra_a: bool = False  # 겸직으로 다른 부서 A급이 열리게 할 수 있는지

    @property
    def shared(self) -> frozenset[str]:
        """앞의 역할도 뒤의 역할도 될 수 있는 것."""
        return self.by_action[CHANGE_ROLE]

    @property
    def give(self) -> frozenset[str]:
        return self.shared | {COMPANY_ADMIN} if self.first else self.shared

    def take(self, *actions: AccountAction) -> frozenset[str]:
        """이 일들 가운데 하나라도 할 수 있는 계정의 역할."""
        roles = frozenset[str]().union(*(self.by_action[action] for action in actions))
        return roles | self.first if CHANGE_ROLE in actions else roles

    def may(self, action: AccountAction, role: str) -> bool:
        return self.everyone or role in self.take(action)

    def allows(self, before: str, after: str) -> bool:
        """앞뒤가 모두 허락된 것이어야 함: 앞을 안 보면 시스템 관리자가 전사 관리자를 사원으로 내리고 새로 정할 수 있음."""
        if self.everyone or {before, after} <= self.shared:
            return True
        return self.names_first(after) and before in self.first

    def names_first(self, after: str) -> bool:
        """전사 관리자가 한 명도 없을 때 그 한 명을 정하는 것인지."""
        return after == COMPANY_ADMIN and bool(self.first)


NOBODY = Reach(dict.fromkeys(ACTIONS, frozenset()))


def reach(ctx: AuthContext, roles: RolesPolicy, rules: AccountPermissions, *, chiefs: int) -> Reach:
    """`chiefs` 는 지금 쓸 수 있는 전사 관리자의 수. 0명일 때만 시스템 관리자가 한 명을 정함(12-26 사용자): 처음 설치 때 필요하고, 규칙이 0줄이어도 열림."""
    alone = chiefs == 0 and has_role(ctx, (ADMIN,))
    return Reach({action: rules.changeable(ctx, roles, action) for action in ACTIONS}, has_role(ctx),
                 frozenset(key for key in roles.roles if not roles.opens_other_depts(key)) if alone else frozenset(), "open_extra_a" in roles.abilities(ctx))


def changes_any(ctx: AuthContext, roles: RolesPolicy, rules: AccountPermissions, *actions: AccountAction) -> bool:
    """설정만으로 보아 이 일(안 적으면 아무 일이나)을 할 수 있는 계정이 하나라도 있는지. 전사 관리자가 없을 때만 열리는 길은 열린 것으로 치고, 정확한 판정은 DB 를 읽는 쪽이 함."""
    return bool(reach(ctx, roles, rules, chiefs=0).take(*(actions or ACTIONS)))


# 회사가 안 바꿨을 때: 역할과 겸직은 인사 발령이라 인사팀장이 부서 관리자까지 하고(12-27 · 12-28 사용자, 22차 153줄은 사원 · 신입까지), 시스템 관리자는 계정의 나머지 일을 함(23차 75 · 120줄).
# 인사팀장의 종료일과 한시 열람은 사원 · 신입만(23차 75 · 120줄, 22차 45줄). 겸직으로 A급이 열리는 쪽은 여기서 허락해도 전사 관리자만(`open_extra_a`)
_HR_MANAGER = {"roles": ["DEPT_MANAGER"], "depts": ["HR"]}
DEFAULT_ACCOUNT_PERMISSIONS = AccountPermissions.model_validate({"rules": [
    {"who": {"roles": ["ADMIN"]}, "roles": ["*"], "actions": [SET_END_DATE, REACTIVATE, DEACTIVATE, GRANT_DEPT]},
    {"who": _HR_MANAGER, "roles": ["EMPLOYEE", "NEW_HIRE", "DEPT_MANAGER"], "actions": [CHANGE_ROLE, SET_EXTRA_DEPTS]},
    {"who": _HR_MANAGER, "roles": ["EMPLOYEE", "NEW_HIRE"], "actions": [SET_END_DATE, GRANT_DEPT]},
]})
