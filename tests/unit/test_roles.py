"""회사의 역할(설정 `roles`): 받는 값, 저장할 값의 꼴, A급의 문. 판정이 규칙의 문장(`view_rules.may_view`)과 같은지는 무작위로."""
import json
import random

import pytest
from pydantic import ValidationError
from view_rules import ADMIN_ALL, COMPANY_PEOPLE, DOCS, MINE, PEOPLE, ROLES, may_view, person, random_roles, random_settings, rule, settings, with_roles

from rag_shared.policy.document_view import can_view, can_view_version, viewer
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DocumentViewPermissions
from rag_shared.policy_settings.roles import DEFAULT_ROLES, FIRST_ROLES, RolesPolicy

HEAD = {"name": "개발본부장", "grade_a": ["ENG", "INF", "PLN"], "can": ["change_a_access"]}


def loaded(raw) -> RolesPolicy:
    return RolesPolicy.model_validate_json(json.dumps(raw))


def test_the_default_is_the_planning_document():
    assert loaded(ROLES) == DEFAULT_ROLES


@pytest.mark.parametrize("raw", [ROLES, with_roles(DIVISION_HEAD=HEAD), with_roles(C_LEVEL={"name": "임원", "grade_a": "all"}), with_roles(ADMIN={"name": "전산"})])
def test_what_is_stored_is_what_was_written(raw):
    """안 적은 칸이 빈 목록으로 저장되면 DB 가 거부하고, `COMPANY_ADMIN` 에 이름 말고 다른 칸이 생김."""
    assert loaded(raw).model_dump(mode="json") == raw


@pytest.mark.parametrize("bad", [
    {}, {"roles": {}}, {"roles": []}, ROLES | {"note": 1}, *({"roles": {key: value for key, value in ROLES["roles"].items() if key != left_out}} for left_out in FIRST_ROLES),
    *(with_roles(**{key: {"name": "이름"}}) for key in ("SYSTEM", "head", "H", "2A", "A-B", "A" * 33, "HEAD\n")),
    *(with_roles(HEAD=value) for value in ({}, None, {"name": ""}, {"name": " 본부장"}, {"name": "가" * 51}, {"name": "사원"}, {"name": "h", "read": []})),
    *(with_roles(HEAD={"name": "h", "grade_a": depts}) for depts in ([], None, ["all"], ["*"], ["PUBLIC"], ["ALL_EMP", "HR"], ["HR", "HR"], "HR", "own_dept", [""], [" HR"], [1])),
    *(with_roles(HEAD={"name": "h", "can": can}) for can in ([], None, ["review_a"], ["read_all"], ["change_a_access", "change_a_access"], "edit_permissions")),
    *(with_roles(COMPANY_ADMIN={"name": "대표"} | more) for more in ({"grade_a": "all"}, {"grade_a": ["own_dept"]}, {"can": ["edit_permissions"]}, {"can": []})),
    *(with_roles(ADMIN={"name": "전산", "grade_a": depts}) for depts in ("all", ["HR"], ["extra_depts"], ["own_dept", "extra_depts"])),
    *(with_roles(**{role: {"name": "이름", "grade_a": depts}}) for role in ("DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE") for depts in ("all", ["HR"], ["own_dept", "HR"])),
])
def test_values_that_are_refused(bad):
    with pytest.raises(ValidationError):
        loaded(bad)


def test_which_roles_open_grade_a_of_other_departments():
    """부서 코드나 "all" 이 있는 역할. 주 · 겸직 부서만 적은 역할은 부서 관리자와 같은 것(설계서 3.2)."""
    policy = loaded(with_roles(HEAD=HEAD, C_LEVEL={"name": "임원", "grade_a": "all"}, TEAM={"name": "팀장", "grade_a": ["own_dept", "extra_depts"]}, MIXED={"name": "섞음", "grade_a": ["own_dept", "HR"]}))
    assert {key for key in policy.roles if policy.opens_other_depts(key)} == {"COMPANY_ADMIN", "HEAD", "C_LEVEL", "MIXED"}


@pytest.mark.parametrize("seed", range(150))
def test_the_two_doors_follow_the_sentences(seed):
    raw, roles = random_settings(random.Random(seed)), random_roles(random.Random(seed))
    policy, role_policy = DocumentViewPermissions.model_validate(raw), loaded(roles)
    for ctx in (*PEOPLE, *COMPANY_PEOPLE):
        v = viewer(ctx, policy, role_policy)
        for doc in DOCS:
            assert can_view(v, doc) is may_view(raw, ctx, doc, roles), (ctx, doc)
            assert can_view_version(v, doc, "C") is may_view(raw, ctx, doc, roles), (ctx, doc)


def test_a_role_needs_both_doors_for_grade_a():
    """역할의 A급 부서만 적고 보기 규칙을 빠뜨리면 안 보이고, 규칙만 넓혀도 안 보임."""
    ctx, doc = person("DIVISION_HEAD", "PLN"), {"security_level": "A", "allowed_depts": ["ENG"], "doc_type": "official_policy"}
    head, plain = loaded(with_roles(DIVISION_HEAD=HEAD)), loaded(with_roles(DIVISION_HEAD={"name": "개발본부장"}))
    wide = DocumentViewPermissions.model_validate(settings(ADMIN_ALL, rule(MINE), rule(["ENG"], ["DIVISION_HEAD"])))
    assert [can_view(viewer(ctx, policy, roles), doc) for policy, roles in ((wide, head), (DEFAULT_DOCUMENT_VIEW_PERMISSIONS, head), (wide, plain), (wide, DEFAULT_ROLES))] == [True, False, False, False]
