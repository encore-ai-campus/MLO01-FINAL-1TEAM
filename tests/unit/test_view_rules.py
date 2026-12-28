"""회사가 정한 문서 보기 규칙: 받는 값과, 파이썬 판정이 규칙의 문장(`view_rules.may_view`)과 같은지. SQL 은 `integration/test_view_rules_db`."""
import json
import random

import pytest
from pydantic import ValidationError
from readers import default_reader
from view_rules import ACCESS, COMPANIES, DOCS, KINDS, MINE, PEOPLE, STAFF, may_view, person, random_settings, rule, settings

from rag_shared.policy.document_view import EVERY_DEPT, Group, can_view, can_view_version, view_sql, viewer
from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DocumentViewPermissions
from rag_shared.policy_settings.roles import DEFAULT_ROLES
from rag_shared.source_check import DOC_TYPES

DEFAULT = DEFAULT_DOCUMENT_VIEW_PERMISSIONS.model_dump(mode="json")
RANDOM = [random_settings(random.Random(seed)) for seed in range(300)]


def loaded(raw) -> DocumentViewPermissions:
    return DocumentViewPermissions.model_validate_json(json.dumps(raw))


def test_the_default_is_the_planning_document():
    """서비스 기획서 v2.0 46 ~ 49줄, 14차 37줄, 25차 36 ~ 40줄, 22차 37줄."""
    assert DEFAULT == settings(rule("all", ["ADMIN"], doc_types=DOC_TYPES, depts=["*"], users=["*"]), rule(MINE, STAFF, doc_types=DOC_TYPES, depts=["*"], users=["*"]))


@pytest.mark.parametrize("bad", [
    {"rules": [rule(MINE)]}, {"hide_answers_citing_levels": []}, settings(), settings(rule(MINE)) | {"note": 1}, settings(rule(MINE) | {"scope": "all"}),
    settings({"who": {"roles": STAFF}}), *(settings(rule(depts)) for depts in ([], ["all"], ["*"], ["PUBLIC"], ["own_dept", "PUBLIC"], ["HR", "HR"], "own_dept", None, [""], [" HR"])),
    settings(rule(MINE, doc_types=[])), settings(rule(MINE, doc_types=["law"])), settings(rule(MINE, [])), settings(rule(MINE, ["COMPANY_ADMIN"])),
    *(settings(rule(MINE), hide=levels) for levels in (["A"], ["D"], ["B", "B"]))])
def test_values_that_are_refused(bad):
    with pytest.raises(ValidationError):
        loaded(bad)


def test_two_equal_rules_and_every_level_to_hide_are_accepted():
    assert loaded(settings(rule(MINE), rule(MINE), hide=["B", "C"])).hide_answers_citing_levels == ("B", "C")


@pytest.mark.parametrize("raw", [DEFAULT, *COMPANIES.values(), *RANDOM], ids=lambda raw: next((name for name, value in COMPANIES.items() if value is raw), ""))
def test_the_judgement_follows_the_sentences(raw):
    policy = loaded(raw)
    for ctx in PEOPLE:
        v = viewer(ctx, policy, DEFAULT_ROLES)
        for doc in DOCS:
            assert can_view(v, doc) is may_view(raw, ctx, doc), (ctx, doc)
            meta = {"security_level": doc["security_level"], "allowed_depts": doc["allowed_depts"], "doc_type": doc["doc_type"]}
            assert can_view_version(v, meta, "C") is may_view(raw, ctx, doc), (ctx, doc)


def test_no_rule_opens_grade_a():
    """규칙을 아무리 넓혀도 기본값에서 못 보던 A급은 그대로 못 봄."""
    widest = settings(rule("all", ["ADMIN", *STAFF]))
    for raw in (widest, *RANDOM):
        policy = loaded(raw)
        for ctx in PEOPLE:
            v, before = viewer(ctx, policy, DEFAULT_ROLES), default_reader(ctx).view
            assert not [doc for doc in DOCS if doc["security_level"] == "A" and can_view(v, doc) and not can_view(before, doc)]


@pytest.mark.parametrize("meta", [{}, {"doc_type": None}, {"doc_type": "law"}, {"doc_type": ["official_policy"]}])
def test_a_version_of_unknown_type_is_closed_to_rules_that_pick_types(meta):
    """모르는 것을 좁힌 규칙에 넣으면 샘. 종류를 가리지 않는 줄에는 그대로 열림."""
    header = {"security_level": "B", "allowed_depts": ["FIN"], **meta}
    ctx = person(extra=["FIN"])
    assert not can_view_version(viewer(ctx, loaded(COMPANIES["겸직 부서는 사규만"]), DEFAULT_ROLES), header, "B")
    assert can_view_version(viewer(ctx, loaded(COMPANIES["신입은 자기 부서만"]), DEFAULT_ROLES), header, "B")


def test_rules_of_the_same_types_become_one_group_and_the_sql_stays_one_line():
    ctx = person("EMPLOYEE", "FIN")
    v = viewer(ctx, loaded(COMPANIES["재무팀은 법무팀 B급도"]), DEFAULT_ROLES)
    assert v.groups == (Group(("PUBLIC", "ALL_EMP", "FIN", "LGL"), None),)
    assert view_sql(v).text == view_sql(default_reader(ctx).view).text and "CASE" not in view_sql(v).text


def test_two_groups_are_wrapped_so_the_planner_does_not_guess_low():
    v = viewer(person("EMPLOYEE", "HR", ["FIN"]), loaded(COMPANIES["겸직 부서는 사규만"]), DEFAULT_ROLES)
    where = view_sql(v)
    assert where.text == ("(CASE WHEN d.allowed_depts && $?::text[] OR d.allowed_depts && $?::text[] AND d.doc_type = ANY($?::text[])"
                          " THEN true ELSE false END AND d.security_level <> 'A')")
    assert where.args == (["PUBLIC", "ALL_EMP", "HR"], ["FIN"], ["official_policy"])


def test_a_search_without_reference_cases_does_not_split_for_them():
    """참고 사례를 좁힌 회사도 참고 사례를 뺀 보통 검색의 SQL 은 기본과 같음."""
    v = viewer(person("EMPLOYEE", "LGL"), loaded(COMPANIES["참고 사례는 인사팀만"]), DEFAULT_ROLES)
    assert len(v.groups) == 2
    assert v.among(DOC_TYPES[:3]) == default_reader(person("EMPLOYEE", "LGL")).view
    assert v.among(DOC_TYPES) == v


def test_a_rule_for_everything_absorbs_the_others():
    raw = settings(rule(["HR"], ["ADMIN"], doc_types=["ojt_guide"]), rule("all", ["ADMIN"]))
    assert viewer(person("ADMIN"), loaded(raw), DEFAULT_ROLES).groups == (EVERY_DEPT,)


def test_the_sample_documents_cover_every_type():
    assert {doc["doc_type"] for doc in DOCS} == set(KINDS) == set(DOC_TYPES) and len(DOCS) == len(ACCESS) * len(KINDS)
