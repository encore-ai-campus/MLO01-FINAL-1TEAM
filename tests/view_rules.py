"""문서 보기 규칙의 시험 자료: 회사 예, 무작위 규칙, 그리고 규칙의 문장만 보고 따로 짠 판정기.

`may_view` 는 앱의 코드를 부르지 않는다. 저장된 JSON 을 그대로 읽어 설계서 2장의 두 문(보기 규칙 · A급)을 차례로 묻는다.
"""
import random
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from rag_shared.auth_context import AuthContext

KINDS = ("official_policy", "standard_template", "ojt_guide", "benchmark_reference")
STAFF = ["DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]
MINE = ["ALL_EMP", "own_dept", "extra_depts"]
ONE_PERSON = UUID(int=77)
ACCESS = (("A", ["HR"]), ("A", ["LGL"]), ("A", ["FIN", "HR"]), ("B", ["HR"]), ("B", ["LGL"]), ("B", ["FIN"]), ("B", ["FIN", "HR"]), ("C", ["ALL_EMP"]), ("D", ["PUBLIC"]))
DOCS = tuple({"security_level": level, "allowed_depts": depts, "doc_type": kind} for level, depts in ACCESS for kind in KINDS)


def rule(allowed_depts, roles=tuple(STAFF), *, doc_types=None, **who) -> dict[str, Any]:
    """규칙 한 줄. 종류를 안 적으면 칸을 뺌."""
    return {"who": {"roles": list(roles), **who}, "allowed_depts": allowed_depts, **({} if doc_types is None else {"doc_types": list(doc_types)})}


def settings(*rules: dict[str, Any], hide=()) -> dict[str, Any]:
    return {"rules": list(rules), "hide_answers_citing_levels": list(hide)}


ADMIN_ALL = rule("all", ["ADMIN"])
COMPANIES = {
    "신입은 자기 부서만": settings(ADMIN_ALL, rule(MINE, ["DEPT_MANAGER", "EMPLOYEE"]), rule(["own_dept", "extra_depts"], ["NEW_HIRE"])),
    "재무팀은 법무팀 B급도": settings(ADMIN_ALL, rule(MINE), rule(["LGL"], depts=["FIN"])),
    "겸직 부서는 사규만": settings(ADMIN_ALL, rule(["ALL_EMP", "own_dept"]), rule(["extra_depts"], doc_types=["official_policy"])),
    "참고 사례는 인사팀만": settings(ADMIN_ALL, rule(MINE, doc_types=KINDS[:3]), rule(MINE, doc_types=["benchmark_reference"], depts=["HR"]), hide=["C"]),  # C급을 못 보게 좁히면 신고의 답변에서도
    "한 사람에게만 법무팀": settings(ADMIN_ALL, rule(MINE), rule(["LGL"], users=[str(ONE_PERSON)])),
    "시스템 관리자도 다른 부서 B급을 못 봄": settings(rule(MINE, ["ADMIN", *STAFF]), hide=["B"]),
}


def person(role: str | None = "EMPLOYEE", dept: str | None = "HR", extra=(), *, status="ACTIVE", kind="user", user=UUID(int=1)) -> AuthContext:
    if kind != "user":
        return AuthContext(principal_type=kind, active_pack="it_service", snapshot_at="2026-12-27T00:00:00+09:00")
    return AuthContext(principal_type="user", user_id=user, status=status, role=role, dept_code=dept, extra_depts=list(extra), active_pack="it_service",
                       snapshot_at="2026-12-27T00:00:00+09:00")


PEOPLE = (person("ADMIN"), person("ADMIN", "FIN"), person("DEPT_MANAGER"), person("DEPT_MANAGER", "FIN", ["HR"]), person(), person(extra=["LGL"]), person(dept=None),
          person("NEW_HIRE"), person("NEW_HIRE", "LGL"), person("EMPLOYEE", "FIN", user=ONE_PERSON), person("DEPT_MANAGER", status="PENDING"), person("ADMIN", status="REJECTED"),
          person(kind="system"), person(kind="anonymous"))


# 역할의 기본값(설계서 2장의 표: 서비스 기획서 46 ~ 48줄, 14차 37줄, 25차 38줄)
ROLES = {"roles": {
    "COMPANY_ADMIN": {"name": "전사 관리자"},
    "ADMIN": {"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["change_a_access", "review_a", "edit_permissions"]},
    "DEPT_MANAGER": {"name": "부서 관리자", "grade_a": ["own_dept", "extra_depts"]}, "EMPLOYEE": {"name": "사원"}, "NEW_HIRE": {"name": "신입"}}}
MADE = ("DIVISION_HEAD", "C_LEVEL")  # 회사가 만든 역할
COMPANY_PEOPLE = (person("COMPANY_ADMIN", "EXEC"), person("COMPANY_ADMIN", None), person("COMPANY_ADMIN", status="PENDING"), *(person(role, dept, extra) for role in MADE for dept, extra in (("HR", ()), ("FIN", ("LGL",)))),
                  person("GHOST"))  # 설정에 없는 역할


def with_roles(**changes) -> dict[str, Any]:
    """기본값에서 역할을 더하거나 바꾼 `roles`."""
    return {"roles": ROLES["roles"] | changes}


def random_roles(rnd: random.Random) -> dict[str, Any]:
    def grade_a(words) -> dict[str, Any]:
        picked = rnd.sample(words, rnd.randint(0, len(words)))
        return {"grade_a": picked} if picked else {}
    changes = {role: {"name": role, **grade_a(["own_dept", "extra_depts"])} for role in STAFF if rnd.random() < .5}
    if rnd.random() < .3:
        changes["ADMIN"] = {"name": "ADMIN"}
    return with_roles(**changes, **{role: {"name": role, **({"grade_a": "all"} if rnd.random() < .3 else grade_a(["own_dept", "extra_depts", "HR", "FIN", "LGL"]))} for role in MADE})


def _applies(who: Mapping[str, Any], ctx: AuthContext) -> bool:
    depts, users = who.get("depts", ["*"]), who.get("users", ["*"])
    if ctx.role not in who["roles"]:
        return False
    if depts != ["*"] and ctx.dept_code not in depts:
        return False
    return users == ["*"] or str(ctx.user_id) in users


def _touches(line: Mapping[str, Any], ctx: AuthContext, doc: Mapping[str, Any]) -> bool:
    if "doc_types" in line and doc["doc_type"] not in line["doc_types"]:
        return False
    if line["allowed_depts"] == "all":
        return True
    for word in line["allowed_depts"]:
        if word == "own_dept" and ctx.dept_code in doc["allowed_depts"]:
            return True
        if word == "extra_depts" and any(dept in doc["allowed_depts"] for dept in ctx.extra_depts):
            return True
        if word in doc["allowed_depts"]:
            return True
    return False


def may_view(raw: Mapping[str, Any], ctx: AuthContext, doc: Mapping[str, Any], roles: Mapping[str, Any] = ROLES) -> bool:
    if doc["security_level"] == "D":
        return True
    if ctx.principal_type == "system":
        return doc["security_level"] == "C"
    if ctx.principal_type != "user" or ctx.status != "ACTIVE":
        return False
    if ctx.role == "COMPANY_ADMIN":
        return True
    if not any(_applies(line["who"], ctx) and _touches(line, ctx, doc) for line in raw["rules"]):
        return False
    if doc["security_level"] != "A":
        return True
    opened = roles["roles"].get(ctx.role, {}).get("grade_a", [])
    if opened == "all":
        return True
    mine = [dept for word in opened for dept in {"own_dept": [ctx.dept_code], "extra_depts": ctx.extra_depts}.get(word, [word])]
    return any(dept in doc["allowed_depts"] for dept in mine)


def random_settings(rnd: random.Random) -> dict[str, Any]:
    def some(values, least=1):
        return rnd.sample(list(values), rnd.randint(least, len(values)))

    def line() -> dict[str, Any]:
        who = {}
        if rnd.random() < .3:
            who["depts"] = some(["HR", "FIN", "LGL"])
        if rnd.random() < .15:
            who["users"] = [str(ONE_PERSON)]
        depts = "all" if rnd.random() < .2 else some([*MINE, "HR", "FIN", "LGL"])[:rnd.randint(1, 4)]
        return rule(depts, some(["ADMIN", *STAFF, *MADE]), doc_types=some(KINDS) if rnd.random() < .5 else None, **who)
    return settings(*(line() for _ in range(rnd.randint(1, 5))), hide=some(["B", "C"], 0))
