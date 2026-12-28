"""시스템 관리자가 고칠 수 있는 설정을 아무리 바꿔도 A급이 새로 열리지 않는다: 보기 규칙과 역할의 A급 부서를 둘 다 지나야 하고, 그런 역할과 자기에게 없는 A급의 일이 든 역할은 주지도 못한다.

무작위로 바꾸는 것은 시스템 관리자의 설정 넷(문서 보기 · 문서 관리 · 올리기와 검수 · 역할 바꾸기). `roles` 는 전사 관리자만 고치므로 그대로 둔다.
"""
import json
import random
from typing import get_args

import pytest
from company_rules import new_setting
from view_rules import COMPANY_PEOPLE, MADE, PEOPLE, STAFF, person, random_roles, random_settings, settings, with_roles

from rag_shared.policy.document_view import can_view, reader
from rag_shared.policy.permission import GATES, Action, decide, granted
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings.account_permissions import ACTIONS, AccountPermissions, reach
from rag_shared.policy_settings.document_permissions import DocumentPermissions, ManageAction
from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
from rag_shared.policy_settings.roles import RolesPolicy


A_DOCS = [{"dept_owner": owner, "doc_type": "official_policy", "security_level": "A", "allowed_depts": depts}
          for owner in ("HR", "FIN") for depts in (["HR"], ["LGL"], ["FIN", "HR"])]
OPEN_DOC = {"dept_owner": "HR", "doc_type": "official_policy", "security_level": "C", "allowed_depts": ["ALL_EMP"]}
EVERY = settings({"who": {"roles": ["ADMIN", *STAFF, *MADE]}, "allowed_depts": "all"})  # 보기 규칙을 끝까지 넓힌 것
READS = [action for action, gate in GATES.items() if gate in (Gate.HANDLE, Gate.REVIEW)]  # 본문이 드러나거나 그 판을 다루는 일


def _manage(rnd: random.Random) -> DocumentPermissions:
    names = ["ADMIN", *STAFF, *MADE]
    return DocumentPermissions.model_validate({"rules": [
        {"who": {"roles": rnd.sample(names, rnd.randint(1, len(names)))}, "scope": rnd.choice(["all", "own_dept", ["FIN"], ["HR", "LGL"]]),
         "actions": rnd.sample(get_args(ManageAction), rnd.randint(1, 12))} for _ in range(rnd.randint(1, 4))]})


def _accounts(rnd: random.Random) -> AccountPermissions:
    names = ["ADMIN", *STAFF, *MADE]
    return AccountPermissions.model_validate({"rules": [
        {"who": {"roles": rnd.sample(names, rnd.randint(1, len(names)))}, "roles": rnd.choice([["*"], rnd.sample(names, rnd.randint(1, len(names)))]),
         "actions": rnd.sample(ACTIONS, rnd.randint(1, 3))} for _ in range(rnd.randint(0, 3))]})


def _opened_by_role(roles: dict, ctx, doc: dict) -> bool:
    """역할의 A급 부서가 이 문서의 열람 부서에 있는지. 설정의 JSON 만 읽음."""
    if ctx.principal_type != "user" or ctx.status != "ACTIVE":
        return False
    if ctx.role == "COMPANY_ADMIN":
        return True
    opened = roles["roles"].get(ctx.role, {}).get("grade_a", [])
    mine = {"own_dept": [ctx.dept_code], "extra_depts": ctx.extra_depts}
    return opened == "all" or any(dept in doc["allowed_depts"] for word in opened for dept in mine.get(word, [word]))


@pytest.mark.parametrize("seed", range(120))
def test_no_change_an_administrator_makes_opens_grade_a(seed):
    rnd = random.Random(seed)
    raw = random_roles(rnd)
    if seed % 2:
        raw["roles"]["ADMIN"] = {"name": "전산"}  # 셋을 뺀 회사
    for key in MADE:
        raw["roles"][key]["can"] = rnd.sample(["change_a_access", "edit_permissions"], rnd.randint(1, 2))
    roles = RolesPolicy.model_validate(raw)
    for views in (random_settings(rnd), EVERY):
        policy, manage, review, accounts = DocumentViewPermissions.model_validate_json(json.dumps(views)), _manage(rnd), new_setting(rnd), _accounts(rnd)
        for ctx in (*PEOPLE, *COMPANY_PEOPLE):
            who = reader(ctx, policy, roles)
            for doc in A_DOCS:
                opened = _opened_by_role(raw, ctx, doc)
                assert opened or not can_view(who.view, doc), (ctx, doc)
                if can_view(who.view, doc) and not roles.opens_other_depts(ctx.role) and ctx.dept_code not in doc["allowed_depts"]:  # 계정 바꾸기의 문이 견주는 부서가 빠짐없는지
                    assert roles.opened_by_extra(ctx.role, ctx.dept_code, ctx.extra_depts) & set(doc["allowed_depts"]), (ctx, doc)
                for g in (granted(who, manage.rules), granted(who, review.rules)):
                    allowed = {action for action in READS if decide(g, action, doc, doc).allowed}
                    if not opened:  # 남는 것은 `review_a` 를 가진 시스템 관리자의 검수뿐
                        assert allowed <= ({Action.APPROVE, Action.REJECT, Action.VIEW_REJECTIONS} if ctx.role == "ADMIN" and "can" in raw["roles"]["ADMIN"] else set()), (ctx, doc, allowed)
                if "change_a_access" not in who.can:  # 열람 값으로도 못 열음
                    assert not any(decide(granted(who, manage.rules), Action.UPDATE_ACL, now, after).allowed for now, after in ((doc, {"security_level": "B", "allowed_depts": ["HR"]}),
                                   (doc, {"security_level": "A", "allowed_depts": [ctx.dept_code or "HR"]}), (OPEN_DOC, {"security_level": "A", "allowed_depts": ["HR"]})))
            if ctx.principal_type == "user" and ctx.role != "COMPANY_ADMIN":  # 다른 부서 A급이 열리는 역할은 규칙에 이름으로 적혀 있어도 주지 못함
                may = reach(ctx, roles, accounts, chiefs=rnd.randint(0, 2))
                assert not [key for key in may.take(*ACTIONS) if roles.opens_other_depts(key)] and not [key for key in may.shared if roles.opens_other_depts(key)]
                works = {key: set(role.get("can", [])) for key, role in raw["roles"].items()}
                assert not [key for roles_ in may.by_action.values() for key in roles_ if works[key] - works.get(ctx.role, set())] and may.give <= may.shared | {"COMPANY_ADMIN"}  # 자기에게 없는 일도 주거나 거두지 못함


def test_what_a_second_department_opens():
    """주 부서는 빼고, "all" 과 없는 역할과 겸직 칸이 없는 역할은 겸직으로 열리는 것이 없음."""
    roles = RolesPolicy.model_validate(with_roles(WIDE={"name": "실장", "grade_a": ["extra_depts", "FIN"]}, C_LEVEL={"name": "임원", "grade_a": "all"}, LEAD={"name": "팀장", "grade_a": ["own_dept"]}))
    opened = {key: set(roles.opened_by_extra(key, "HR", ["HR", "LGL"])) for key in (*roles.roles, "GHOST")}
    assert opened == {**dict.fromkeys((*roles.roles, "GHOST"), set()), "DEPT_MANAGER": {"LGL"}, "WIDE": {"LGL"}}


def test_the_samples_reach_every_side():
    """무작위가 막힌 쪽만 만들지 않았는지."""
    seen = set()
    for seed in range(120):
        raw = random_roles(random.Random(seed))
        roles = RolesPolicy.model_validate(raw)
        for ctx in (person("DIVISION_HEAD"), person("C_LEVEL", "FIN"), person("EMPLOYEE")):
            seen |= {(ctx.role, can_view(reader(ctx, DocumentViewPermissions.model_validate(EVERY), roles).view, doc)) for doc in A_DOCS}
    assert seen == {(role, side) for role in ("DIVISION_HEAD", "C_LEVEL", "EMPLOYEE") for side in (True, False)}
