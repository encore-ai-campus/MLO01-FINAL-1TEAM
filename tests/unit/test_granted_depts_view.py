"""한시로 열린 부서(23차 121줄)는 읽기에만, B급까지만 듣는다. 어떤 보기 규칙과 역할에서도 A급의 답은 한 칸도 바뀌지 않는다."""
import asyncio
import random
from dataclasses import replace
from types import SimpleNamespace

import pytest
from view_rules import ADMIN_ALL, COMPANIES, COMPANY_PEOPLE, KINDS, MADE, MINE, PEOPLE, STAFF, person, random_roles, random_settings, rule, settings, with_roles

from rag_api.knowledge_engine.acl import acl_predicate, visible_predicate
from rag_shared.auth_context import resolve_auth_context
from rag_shared.current_version import today_kst
from rag_shared.errors import ApiError
from rag_shared.policy.document_view import can_view, can_view_version, reader
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
from rag_shared.policy_settings.roles import RolesPolicy

DOCS = [{"security_level": level, "allowed_depts": list(depts), "doc_type": kind}
        for level in "AB" for depts in (("HR",), ("FIN",), ("LGL",), ("FIN", "HR"), ("LGL", "OPS")) for kind in KINDS]


def with_grants(ctx, *depts):
    return ctx.model_copy(update={"granted_depts": list(depts)})


def asker(ctx, views: dict, roles: dict):
    return reader(ctx, DocumentViewPermissions.model_validate(views), RolesPolicy.model_validate(roles))


@pytest.mark.parametrize("seed", range(80))
def test_a_grant_opens_grade_b_of_that_department_and_nothing_else(seed):
    rnd = random.Random(seed)
    views, roles = list(COMPANIES.values())[seed] if seed < len(COMPANIES) else random_settings(rnd), random_roles(rnd)
    for ctx in (*PEOPLE, *COMPANY_PEOPLE, *(person(role, "OPS", ("FIN",)) for role in (*STAFF, *MADE))):
        for depts in (("HR",), ("LGL", "OPS")):
            plain, lent = asker(ctx, views, roles), asker(with_grants(ctx, *depts), views, roles)
            assert lent.view == plain.view  # 관리 · 검수 · 올리기가 묻는 범위는 그대로
            for doc in DOCS:
                want = can_view(plain.view, doc) or doc["security_level"] == "B" and bool(set(depts) & set(doc["allowed_depts"]))
                assert can_view(lent.reads, doc) is want, (ctx, depts, doc)
                assert can_view_version(lent.reads, doc, "B") is want, (ctx, depts, doc)


# 한시 부서를 보기 규칙의 묶음(`groups`)에 섞으면 A급이 열리는 네 길: 까닭 → (역할의 A급 칸, 보기 규칙, 요청자, 한시 부서, A급 문서)
OWN = rule(["ALL_EMP", "own_dept"], [*STAFF, *MADE])
WAYS = {
    "역할의 A급 칸이 모두": ("all", settings(ADMIN_ALL, OWN), person("C_LEVEL", "FIN"), "HR", ["HR"], "official_policy"),
    "역할의 A급 칸에 그 부서의 이름": (["HR"], settings(ADMIN_ALL, OWN), person("C_LEVEL", "FIN"), "HR", ["HR"], "official_policy"),
    "문서의 종류 때문에 자기 부서로는 안 닿음": (["own_dept"], settings(ADMIN_ALL, rule(MINE, MADE, doc_types=["ojt_guide"])), person("C_LEVEL", "FIN"), "HR", ["FIN", "HR"], "official_policy"),
    "보기 규칙에 자기 부서 줄이 없음": (["own_dept"], settings(ADMIN_ALL, rule(["ALL_EMP"], MADE)), person("C_LEVEL", "FIN"), "HR", ["FIN", "HR"], "official_policy"),
}


@pytest.mark.parametrize("way", WAYS)
def test_grade_a_stays_closed_where_only_the_view_rule_held_it(way):
    grade_a, views, ctx, dept, depts, kind = WAYS[way]
    who = asker(with_grants(ctx, dept), views, with_roles(C_LEVEL={"name": "임원", "grade_a": grade_a}))
    doc = {"security_level": "A", "allowed_depts": depts, "doc_type": kind}
    assert not can_view(who.view, doc) and not can_view(who.reads, doc)
    assert can_view(who.reads, doc | {"security_level": "B"})
    mixed = replace(who.view, groups=(*who.view.groups, replace(who.view.groups[0], depts=(dept,), doc_types=None)))
    assert can_view(mixed, doc)  # 이 예가 정말 그 길인지


def test_the_sql_asks_the_grade_of_the_lent_departments_and_every_search_condition_carries_them():
    who = asker(with_grants(person(), "FIN"), COMPANIES["한 사람에게만 법무팀"], with_roles())
    for gate in (Gate.READ, Gate.DERIVE):
        for where in (acl_predicate(who, ["base"], today_kst(), gate=gate), visible_predicate(who, ["base"], gate=gate)):
            assert "OR d.security_level <> 'A' AND d.allowed_depts && $?::text[] THEN true ELSE false END)" in where.text and ["FIN"] in where.args


def _request(app_state) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(active_pack="it_service", trace_id="t"), app=SimpleNamespace(state=app_state))


def test_the_server_fills_the_field_and_a_provider_may_not():
    class Conn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def fetchrow(self, sql, user_id):
            return {"approved": True, "expired": False, "access_end_date": None, "granted_depts": ["HR"] if "user_dept_grant" in sql else []}
    pool = SimpleNamespace(acquire=Conn)

    async def answered(ctx, **state):
        async def provider(_):
            return ctx
        return await resolve_auth_context(_request(SimpleNamespace(pool=pool, **state)), provider)
    ctx = person("EMPLOYEE", "FIN")
    assert asyncio.run(answered(ctx, reads_dept_grants=True)).granted_depts == ["HR"]
    assert asyncio.run(answered(ctx)).granted_depts == []  # 접수 앱: 표를 읽지 않음
    assert asyncio.run(answered(person("EMPLOYEE", status="PENDING"), reads_dept_grants=True)).granted_depts == []
    for wrong in (with_grants(ctx, "HR"), with_grants(person(kind="anonymous"), "HR"), with_grants(person(kind="system"), "HR")):
        with pytest.raises(ApiError) as stopped:
            asyncio.run(answered(wrong, reads_dept_grants=True))
        assert stopped.value.http_status == 503
