"""회사의 역할: 화면에 보이는 이름, A급이 열리는 부서, A급이 걸린 일. 전사 관리자만 고친다.

- 역할이 하는 나머지 일은 권한 설정들이 정한다. 새 역할은 아무 데도 적지 않으면 공개 문서만 본다.
- `COMPANY_ADMIN` 는 늘 모두 되므로 이름만 적는다. 처음부터 있는 다섯은 뺄 수 없고, 가입 승인만으로 남의 부서 A급이 열리지 않게 부서 코드와 "all" 을 받지 않는다.
- 안 적은 칸은 "없음"이다. 저장할 때도 적지 않은 채로 둔다.
- 역할의 이름은 `account_role` 표에도 있고(계정이 가리킴) 거기서는 지우지 않는다.
"""
from collections.abc import Iterable, Mapping
from typing import Annotated, Literal, get_args

from pydantic import AfterValidator, StringConstraints, model_serializer, model_validator

from rag_shared.auth_context import AuthContext, RoleKey
from rag_shared.policy import ADMIN
from rag_shared.policy.who import COMPANY_ADMIN, DeptCode, PolicyModel, has_role, listed

# A급이 걸린 열람 값 · 소관 바꾸기, 볼 수 없는 문서의 검수, 권한 설정(이름이 `_permissions` 로 끝나는 것) 고치기, 겸직으로 다른 부서 A급이 열리게 하기
Ability = Literal["change_a_access", "review_a", "edit_permissions", "open_extra_a"]
GRADE_A_WORDS = ("own_dept", "extra_depts")  # 그 사람의 주 부서 · 겸직 부서. 부서 코드가 아님
GradeADept = Literal["own_dept", "extra_depts"] | DeptCode
FIRST_ROLES: Mapping[str, tuple[str, ...]] = {  # 처음부터 있는 역할 → A급 칸에 적을 수 있는 것. 시스템 관리자는 겸직이 없음(25차 36줄)
    COMPANY_ADMIN: (), ADMIN: ("own_dept",), "DEPT_MANAGER": GRADE_A_WORDS, "EMPLOYEE": GRADE_A_WORDS, "NEW_HIRE": GRADE_A_WORDS}


def _trimmed(name: str) -> str:
    if name != name.strip() or "\x00" in name:
        raise ValueError("role names must be trimmed and without NUL")
    return name


def _departments(depts: tuple[str, ...]) -> tuple[str, ...]:
    if wrong := {"*", "PUBLIC", "ALL_EMP"} & set(depts):  # A급 문서의 열람 부서가 될 수 없음
        raise ValueError(f"'{min(wrong)}' is not accepted here: use 'all' for every department")
    return depts


class RoleSetting(PolicyModel):
    name: Annotated[str, StringConstraints(min_length=1, max_length=50), AfterValidator(_trimmed)]
    grade_a: Literal["all"] | Annotated[tuple[GradeADept, ...], AfterValidator(listed), AfterValidator(_departments)] = ()
    can: Annotated[tuple[Ability, ...], AfterValidator(listed)] = ()

    @model_serializer(mode="wrap")
    def _written_only(self, dump):
        """안 적은 칸은 저장할 값에도 없음: `COMPANY_ADMIN` 에는 이름 말고 아무것도 없어야 하고, 빈 목록은 받지 않음."""
        return {name: value for name, value in dump(self).items() if value}


class RolesPolicy(PolicyModel):
    roles: dict[RoleKey, RoleSetting]

    @model_validator(mode="after")
    def check_roles(self):
        if missing := FIRST_ROLES.keys() - self.roles:
            raise ValueError(f"{min(missing)} cannot be left out")
        if len({role.name for role in self.roles.values()}) != len(self.roles):
            raise ValueError("role names must differ")
        for key, role in self.roles.items():
            if key == COMPANY_ADMIN and role.can:
                raise ValueError("COMPANY_ADMIN may do everything: write only its name")
            if "review_a" in role.can and key != ADMIN:
                raise ValueError("review_a is only for ADMIN: other roles review what they can see")
            if key in FIRST_ROLES and not (role.grade_a != "all" and set(role.grade_a) <= set(FIRST_ROLES[key])):
                raise ValueError(f"{key} accepts only {list(FIRST_ROLES[key])} in grade_a: add a role for other departments")
        return self

    def abilities(self, ctx: AuthContext) -> frozenset[str]:
        """이 사람의 역할이 하는 A급이 걸린 일. 전사 관리자는 모두, 설정에 없는 역할과 승인 전은 없음."""
        if ctx.principal_type != "user" or ctx.status != "ACTIVE":
            return frozenset()
        role = self.roles.get(ctx.role)
        return frozenset(get_args(Ability) if has_role(ctx) else role.can if role else ())

    def names_with(self, ability: Ability) -> list[str]:
        """이 일을 하는 역할들의 이름(누구에게 부탁할지 알릴 때). 전사 관리자는 모두 함."""
        names, first = [role.name for key, role in self.roles.items() if key == COMPANY_ADMIN or ability in role.can], self.roles[COMPANY_ADMIN].name
        return [first, *(name for name in names if name != first)]  # 저장한 값은 DB 가 이름의 길이 차례로 돌려줘, 전사 관리자를 앞에 둠

    def name_of(self, key: str) -> str:
        """화면에 보이는 이름. 설정에 없는 역할은 역할 값 그대로."""
        return self.roles[key].name if key in self.roles else key

    def opens_other_depts(self, key: str) -> bool:
        """다른 부서 A급이 열리는 역할인지: 전사 관리자와, A급 칸에 부서 코드나 "all" 이 있는 역할. 주거나 거두는 것은 전사 관리자뿐."""
        grade_a = self.roles[key].grade_a
        if key == COMPANY_ADMIN or grade_a == "all":
            return True
        return not set(grade_a) <= set(GRADE_A_WORDS)

    def extra_opens_a(self, key: str) -> bool:
        """겸직 부서의 A급까지 열리는 역할인지. "all" 은 겸직과 상관없이 이미 열려 있어 아님(글이라 아래가 거짓)."""
        role = self.roles.get(key)
        return role is not None and "extra_depts" in role.grade_a

    def opened_by_extra(self, key: str, dept_code: str | None, extra_depts: Iterable[str]) -> frozenset[str]:
        """이 역할이 이 겸직을 가지면 A급이 열리는 주 부서 밖의 부서. 역할 · 겸직 · 계정의 상태를 바꾸는 길은 모두 앞뒤의 이것을 견줌: 새로 열리는 부서가 있으면
        `open_extra_a` 가 있는 사람만 함(A급을 누가 읽는지는 전사 관리자만 정함, 12-27 사용자). 하나씩 보면 겸직 주기와 역할 올리기가 따로 지나가 A급이 열림."""
        return frozenset(extra_depts) - {dept_code} if self.extra_opens_a(key) else frozenset()


# 회사가 안 바꿨을 때(서비스 기획서 v2.0 46 ~ 48줄, 14차 37줄, 19차 36줄, 25차 36 ~ 38줄): 사원과 신입은 A급을 못 봄
DEFAULT_ROLES = RolesPolicy.model_validate({"roles": {
    "COMPANY_ADMIN": {"name": "전사 관리자"},
    "ADMIN": {"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["change_a_access", "review_a", "edit_permissions"]},
    "DEPT_MANAGER": {"name": "부서 관리자", "grade_a": ["own_dept", "extra_depts"]},
    "EMPLOYEE": {"name": "사원"},
    "NEW_HIRE": {"name": "신입"},
}})
