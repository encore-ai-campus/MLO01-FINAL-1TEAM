"""규칙을 적는 말(회사 설정의 권한 규칙 공용): 누가(`Who`), 부서 · 역할 · 종류의 이름, 목록의 검사."""
from collections.abc import Collection
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints

from rag_shared.auth_context import AuthContext, RoleKey
from rag_shared.source_check import DEPT_CODE_MAX

COMPANY_ADMIN = "COMPANY_ADMIN"  # 전사 관리자(기본은 대표이사). 규칙에 적지 않아도 모두 됨
DocType = Literal["official_policy", "standard_template", "ojt_guide", "benchmark_reference"]
SecurityLevel = Literal["A", "B", "C", "D"]
ScopeWord = Literal["all", "own_dept"]
ANY = ("*",)
SCOPE_WORDS = ("all", "own_dept")


class PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


def check_unique(values: tuple[str, ...], field: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{field} must not contain duplicate values")


def listed(values: tuple[str, ...]) -> tuple[str, ...]:
    if not values:
        raise ValueError("must not be empty")
    if len(set(values)) != len(values):
        raise ValueError("must not contain duplicate values")
    if "*" in values and len(values) > 1:
        raise ValueError("'*' must be the only value")
    return values


def _not_the_company_admin(role: str) -> str:
    if role == COMPANY_ADMIN:  # 줄여 적은 값이 듣는 줄로 읽힘
        raise ValueError("'COMPANY_ADMIN' may do everything and is not written in a rule")
    return role


RoleName = Annotated[RoleKey, AfterValidator(_not_the_company_admin)]  # 규칙에 적는 역할. 있는 역할인지는 저장하는 API 가 봄


def some_rules(rules: tuple) -> tuple:
    if not rules:
        raise ValueError("must not be empty")
    return rules


def _dept_code(code: str) -> str:
    if code != code.strip() or "\x00" in code:
        raise ValueError("department codes must be trimmed and without NUL")
    if code in SCOPE_WORDS:  # 부서 이름으로 읽혀 아무 문서도 안 잡힘
        raise ValueError(f"'{code}' is a scope word, not a department code")
    return code


DeptCode = Annotated[str, StringConstraints(min_length=1, max_length=DEPT_CODE_MAX), AfterValidator(_dept_code)]
Depts = Annotated[tuple[DeptCode, ...], AfterValidator(listed)]


def _named_depts(codes: tuple[str, ...]) -> tuple[str, ...]:
    if codes == ANY:
        raise ValueError("use 'all' instead of ['*']")
    return codes


Scope = ScopeWord | Annotated[Depts, AfterValidator(_named_depts)]  # 어느 부서까지
UserId = Annotated[str, StringConstraints(pattern=r"^(\*|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")]


class Who(PolicyModel):
    """세 칸이 모두 맞는 사람. 빈 목록은 모두에게 열리는 실수라 거부하고, 모두는 `*` 로 적음."""
    roles: Annotated[tuple[RoleName, ...], AfterValidator(listed)]
    depts: Depts = ANY  # 그 사람의 주 부서
    users: Annotated[tuple[UserId, ...], AfterValidator(listed)] = ANY


def has_role(ctx: AuthContext, roles: Collection[str] = ()) -> bool:
    """전사 관리자이거나 이 역할들 가운데 하나인지. 전사 관리자는 안 되는 일이 없어(12-27 사용자) 요청자의 역할은 모두 여기에 물음. `roles` 를 비우면 전사 관리자인지만."""
    return ctx.role == COMPANY_ADMIN or ctx.role in roles


def own_dept(ctx: AuthContext) -> str | None:
    """`own_dept` 규칙이 견줄 부서. 비었거나 공백뿐이면 없음."""
    return ctx.dept_code if (ctx.dept_code or "").strip() else None


def who_is(who: Who, ctx: AuthContext) -> bool:
    asked = ((who.roles, ctx.role), (who.depts, ctx.dept_code), (who.users, str(ctx.user_id)))
    return all(allowed == ANY or value in allowed for allowed, value in asked)
