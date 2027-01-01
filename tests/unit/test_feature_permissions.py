"""관리 화면의 권한 규칙(`feature_permissions`): 맞는 줄을 합치는 것, 저장할 때 막는 값, 옛 설정(`admin_features`)을 읽은 판정이 옛 판정과 같은지."""
import itertools
import random

import pytest
from feature_rules import feature_rules as rules
from pydantic import ValidationError
from readers import default_reader
from view_rules import person

from rag_shared.policy.features import BY_DEPT, FEATURES, features
from rag_shared.policy_settings.admin_features import AdminFeatures
from rag_shared.policy_settings.feature_permissions import DEFAULT_FEATURE_PERMISSIONS, FeaturePermissions, from_admin_features

ROLES = ("COMPANY_ADMIN", "ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE", "DIVISION_HEAD")


def asked(policy: FeaturePermissions, ctx) -> dict:
    """일마다 할 수 있는 부서. 못 하면 빠지고, 주 부서를 몰라 정할 수 없으면 '모름'."""
    mine = features(default_reader(ctx), policy.rules)
    return {name: "모름" if mine.needs_dept(name) else mine.depts(name) for name in FEATURES if mine.may(name)}


def test_the_default_is_what_the_documents_say():
    """감사 19차 83줄, 사전 14차 38줄, 신고 22차 56줄, 내보내기 22차 39줄, 업무 팩 25차 36줄, 부서 질문 26차 82줄, 공개 질문 22차 91줄, 지식의 할 일 시나리오 v2.5 151줄."""
    everything = dict.fromkeys(FEATURES, "all")
    assert asked(DEFAULT_FEATURE_PERMISSIONS, person("ADMIN", None)) == asked(DEFAULT_FEATURE_PERMISSIONS, person("COMPANY_ADMIN", None)) == everything
    assert asked(DEFAULT_FEATURE_PERMISSIONS, person("DEPT_MANAGER", "FIN", ["HR"])) == dict.fromkeys(("review_feedback", "edit_dept_questions", "review_knowledge"), ("FIN",))  # 겸직 부서는 아님
    assert asked(DEFAULT_FEATURE_PERMISSIONS, person("DEPT_MANAGER", " ")) == dict.fromkeys(("review_feedback", "edit_dept_questions", "review_knowledge"), "모름")
    for ctx in (person("EMPLOYEE"), person("NEW_HIRE"), person("DIVISION_HEAD"), person("ADMIN", status="PENDING"), person("COMPANY_ADMIN", status="REJECTED"), person(kind="anonymous"), person(kind="system")):
        assert asked(DEFAULT_FEATURE_PERMISSIONS, ctx) == {}


def test_without_a_rule_only_the_company_administrator_is_left():
    assert asked(rules(), person("COMPANY_ADMIN")) == dict.fromkeys(FEATURES, "all") and asked(rules(), person("ADMIN")) == {}


def test_every_matching_line_is_added_up():
    """재무팀장이 재무 · 구매 두 부서, 인사팀 직원 한 사람에게 추천 질문, 감사 담당."""
    policy = rules(("DEPT_MANAGER", "own_dept", ["review_feedback"]), ({"roles": ["DEPT_MANAGER"], "depts": ["FIN"]}, ["PUR", "FIN"], ["review_feedback"]),
                   ({"roles": ["EMPLOYEE"], "users": [str(person().user_id)]}, ["HR"], ["edit_dept_questions"]), ("AUDITOR", "all", ["view_audit"]))
    assert asked(policy, person("DEPT_MANAGER", "FIN")) == {"review_feedback": ("FIN", "PUR")}
    assert asked(policy, person("DEPT_MANAGER", "HR")) == {"review_feedback": ("HR",)}
    assert asked(policy, person("EMPLOYEE", "HR")) == {"edit_dept_questions": ("HR",)}
    assert asked(policy, person("AUDITOR", None)) == {"view_audit": "all"}
    wide = rules(("DEPT_MANAGER", "own_dept", ["review_feedback"]), ("DEPT_MANAGER", ["PUR"], ["review_feedback"]))
    assert asked(wide, person("DEPT_MANAGER", None)) == {"review_feedback": ("PUR",)}  # 부서를 적은 줄이 하나라도 있으면 그 줄로 일함
    assert asked(rules(("ADMIN", ["PUR"], ["review_feedback"]), ("ADMIN", "all", ["review_feedback"])), person("ADMIN")) == {"review_feedback": "all"}


@pytest.mark.parametrize("scope", ["own_dept", ["FIN"]])
@pytest.mark.parametrize("action", sorted(set(FEATURES) - BY_DEPT))
def test_a_job_without_a_department_takes_only_the_whole_company(action, scope):
    with pytest.raises(ValidationError):
        rules(("ADMIN", scope, [action]))
    with pytest.raises(ValidationError):
        rules(("ADMIN", scope, ["review_feedback", action]))
    assert rules(("ADMIN", "all", [action]))


@pytest.mark.parametrize("row", [("COMPANY_ADMIN", "all", ["view_audit"]), ("ADMIN", ["*"], ["review_feedback"]), ("ADMIN", ["own_dept"], ["review_feedback"]), ("ADMIN", [], ["review_feedback"]), ("ADMIN", "all", []),
                                 ("ADMIN", "all", ["view_audit", "view_audit"]), ("ADMIN", "all", ["browse"]), ({"roles": []}, "all", ["view_audit"])])
def test_lines_that_would_do_nothing_or_too_much_are_refused(row):
    with pytest.raises(ValidationError):
        rules(row)


ADDED = ("review_knowledge", "manage_departments")  # 옮긴 뒤에 생긴 일: 옛 값과 상관없이 기본 줄로


def before(old: AdminFeatures, ctx) -> dict:
    """옮기기 전의 판정(`2f3fc1a9` 의 `deps.py` · `admin_settings.py` · `settings/ojt.py` · `settings/policies.py`, 접수 앱의 `ingestion.py`)을 문장대로 다시 적은 것."""
    company_admin, no_dept = ctx.role == "COMPANY_ADMIN", not (ctx.dept_code or "").strip()
    found = {name: "all" for name, setting in (("view_audit", old.audit_logs), ("edit_dictionary", old.ontology), ("export_golden", old.golden_export)) if company_admin or ctx.role in setting.roles}
    scope = "all" if company_admin else getattr(old.feedback_review.roles.get(ctx.role), "scope", None)
    if scope:
        found["review_feedback"] = "all" if scope == "all" else "모름" if no_dept else (ctx.dept_code,)
    if company_admin or ctx.role == "ADMIN":
        found |= dict.fromkeys(("manage_packs", "edit_dept_questions", "edit_public_questions", "edit_settings", "view_uploads", *ADDED), "all")
    elif ctx.role == "DEPT_MANAGER":
        found |= dict.fromkeys(("edit_dept_questions", "review_knowledge"), "모름" if no_dept else (ctx.dept_code,))
    return found


def old_values() -> list[dict]:
    """이름을 댄 모양과 무작위 200벌(안 적은 칸, 빈 목록, 범위 바꿈, 회사가 만든 역할)."""
    rnd, made = random.Random(3), []
    for _ in range(200):
        value = {name: {"roles": rnd.choice([[], ["ADMIN"]])} for name in ("audit_logs", "ontology") if rnd.random() < .6}
        if rnd.random() < .6:
            value["golden_export"] = {"roles": rnd.sample(ROLES[1:], rnd.randint(0, 3))}
        if rnd.random() < .7:
            value["feedback_review"] = {"roles": {role: {"scope": rnd.choice(["all", "own_dept"])} for role in rnd.sample(ROLES[1:], rnd.randint(0, 4))}}
        made.append(value)
    return [{}, {"audit_logs": {}}, {"audit_logs": {"roles": []}}, {"feedback_review": {"roles": {"ADMIN": {"scope": "all"}}}}, {"feedback_review": {"roles": {}}},
            {"feedback_review": {"roles": {"ADMIN": {"scope": "own_dept"}, "EMPLOYEE": {"scope": "all"}}}}, {"golden_export": {"roles": ["ADMIN", "DIVISION_HEAD"]}}, *made]


def test_an_old_value_is_judged_as_before():
    people = [person(role, dept, extra) for role, (dept, extra) in itertools.product((*ROLES, "GHOST"), (("FIN", ()), ("HR", ("FIN",)), (None, ())))]
    for value in old_values():
        old = AdminFeatures.model_validate(value)
        now = from_admin_features(old)
        assert FeaturePermissions.model_validate_json(now.model_dump_json()) == now
        for ctx in people:
            assert asked(now, ctx) == before(old, ctx), (value, ctx.role, ctx.dept_code)
    assert from_admin_features(AdminFeatures()) == DEFAULT_FEATURE_PERMISSIONS
