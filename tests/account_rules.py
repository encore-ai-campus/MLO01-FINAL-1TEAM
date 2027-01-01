"""누가 누구의 역할을 바꿀 수 있는지: 설계서 3.2 와 지시서의 문장만 보고 따로 짠 판정기. 앱의 코드를 부르지 않고 저장된 JSON 을 그대로 읽는다."""
from collections.abc import Mapping
from typing import Any, NamedTuple

FIRST = ("COMPANY_ADMIN", "ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")


class Person(NamedTuple):
    name: str
    role: str
    dept: str = "HR"
    extra: tuple[str, ...] = ()


def opens_other(roles: Mapping[str, Any], role: str) -> bool:
    """A급 부서에 부서 이름이나 "모두"를 적은 역할, 그리고 전사 관리자."""
    if role == "COMPANY_ADMIN":
        return True
    opened = roles["roles"][role].get("grade_a", [])
    return opened == "all" or any(dept not in ("own_dept", "extra_depts") for dept in opened)


def _rule_reaches(rules: Mapping[str, Any], roles: Mapping[str, Any], who: Person, role: str, action: str = "change_role") -> bool:
    if opens_other(roles, role):
        return False
    if any(work not in roles["roles"][who.role].get("can", []) for work in roles["roles"][role].get("can", [])):  # 자기에게 없는 일은 주지도 거두지도 못함
        return False
    for line in rules["rules"]:
        if action not in line.get("actions", ["change_role"]):
            continue
        depts = line["who"].get("depts", ["*"])
        if who.role in line["who"]["roles"] and (depts == ["*"] or who.dept in depts) and (line["roles"] == ["*"] or role in line["roles"]):
            return True
    return False


def answer(rules, roles, people: list[Person], actor: Person, target: Person, after: str) -> str:
    """`ok` · `same` 이나 막은 까닭. `people` 은 승인된 계정 모두(요청자와 바꿀 사람도 듦)."""
    before, chiefs = target.role, sum(p.role == "COMPANY_ADMIN" for p in people)

    def may(role: str) -> bool:
        return actor.role == "COMPANY_ADMIN" or _rule_reaches(rules, roles, actor, role)
    first_chief = actor.role == "ADMIN" and chiefs == 0
    if not first_chief and not any(may(role) for role in roles["roles"]):
        return "ROLE_REQUIRED"
    if after not in roles["roles"]:
        return "VALIDATION_FAILED"
    if not (may(before) and may(after)) and not (first_chief and after == "COMPANY_ADMIN" and not opens_other(roles, before)):
        return "ROLE_REQUIRED"
    if before == after:
        return "same"
    if actor.name == target.name:
        return "OWN_ROLE"
    if before in ("COMPANY_ADMIN", "ADMIN") and sum(p.role == before for p in people) == 1:
        return "LAST_HOLDER"
    if after == "ADMIN" and target.extra:
        return "HAS_EXTRA_DEPTS"
    return "ok"


def may_touch(rules, roles, actor: Person, target: Person, action: str) -> bool:
    """종료일 바꾸기 · 되살리기: 전사 관리자는 모두, 그 밖은 그 일이 적힌 줄의 역할만(23차 75줄). 다른 부서 A급이 열리는 역할의 계정은 전사 관리자만."""
    return actor.role == "COMPANY_ADMIN" or _rule_reaches(rules, roles, actor, target.role, action)
