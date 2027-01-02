"""볼 수 있나(`rag_shared.policy.document_view`)가 기획 원문의 표(`permission_table`)와 같은지. 같은 표를 SQL 로 고르는 것은 `integration/test_document_view_db`."""
import json
from typing import get_args

import pytest
from permission_table import DOCUMENTS, VIEW, WHAT, does, opened, requester

from readers import default_reader, sees
from rag_shared.policy.document_view import EVERY_DEPT, Group, Viewer, can_view, can_view_version, not_view_sql, restored_view, stored_view, view_sql
from rag_shared.policy.permission import Action, Decision, decide, granted
from rag_shared.policy_settings.document_permissions import DEFAULT_DOCUMENT_PERMISSIONS, ManageAction
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS
from rag_shared.sql import Sql


def a_doc(level: str, depts: list[str], doc_type: str | None = "official_policy") -> dict:
    return {"security_level": level, "allowed_depts": depts, "doc_type": doc_type}


@pytest.mark.parametrize("who", VIEW)
def test_who_views_which_document(who):
    v = default_reader(requester(who)).reads
    assert {cell for cell, (_, depts, level) in DOCUMENTS.items() if can_view(v, a_doc(level, depts))} == opened(VIEW[who])


@pytest.mark.parametrize("who", VIEW)
def test_an_older_version_is_judged_by_its_own_header(who):
    """문서가 지금 C급이어도 A급이던 판은 A급으로 봄."""
    v = default_reader(requester(who)).reads
    assert {cell for cell, (_, depts, level) in DOCUMENTS.items()
            if can_view_version(v, {"security_level": level, "allowed_depts": depts}, "C")} == opened(VIEW[who])


@pytest.mark.parametrize("meta", [{}, {"security_level": "C"}, {"security_level": "C", "allowed_depts": "ALL_EMP"}, {"allowed_depts": ["ALL_EMP", 3]}])
def test_an_unreadable_header_is_closed_but_to_whoever_sees_every_document(meta):
    assert [who for who in VIEW if can_view_version(default_reader(requester(who)).reads, meta, "C")] == ["전사 관리자"]


def test_a_header_without_a_grade_takes_the_documents_grade():
    v = default_reader(requester("사원")).view
    assert [can_view_version(v, {"security_level": level, "allowed_depts": ["HR"]}, now) for level, now in ((None, "A"), ("Z", "A"), (None, "B"))] == [False, False, True]


def test_the_system_account_reads_what_every_employee_reads():
    ctx = requester("비로그인").model_copy(update={"principal_type": "system"})
    assert default_reader(ctx).view == sees(("PUBLIC", "ALL_EMP"), ())


def test_an_administrators_default_view_matches_employee_and_blocks_grade_a():
    """기본값에서 시스템 관리자는 사원과 같이 전 직원 문서와 자기 부서 B급까지만 봄. 자기 · 다른 부서 A급과 다른 부서 B급은 막히고, 명시적 허용 · 전사 관리자는 분리해 열림."""
    from rag_shared.policy.document_view import reader
    from rag_shared.policy_settings.document_view_permissions import DEFAULT_DOCUMENT_VIEW_PERMISSIONS, DocumentViewPermissions
    from rag_shared.policy_settings.roles import DEFAULT_ROLES, RolesPolicy

    admin, staff = requester("시스템 관리자"), requester("사원")
    v_admin, v_staff = default_reader(admin).view, default_reader(staff).view
    assert v_admin == v_staff == sees(("PUBLIC", "ALL_EMP", "HR"), ())
    assert default_reader(admin.model_copy(update={"extra_depts": ["FIN"]})).view.grade_a == ()
    for v in (v_admin, v_staff):
        assert not can_view(v, a_doc("A", ["HR"])) and not can_view(v, a_doc("A", ["FIN"])) and not can_view(v, a_doc("B", ["FIN"]))
        assert can_view(v, a_doc("B", ["HR"])) and can_view(v, a_doc("C", ["ALL_EMP"])) and can_view(v, a_doc("D", ["PUBLIC"]))
    opened_a = RolesPolicy.model_validate({"roles": {**DEFAULT_ROLES.model_dump()["roles"], "ADMIN": {"name": "시스템 관리자", "grade_a": ["own_dept"], "can": ["change_a_access"]}}})
    v_explicit_a = reader(admin, DEFAULT_DOCUMENT_VIEW_PERMISSIONS, opened_a).view
    assert can_view(v_explicit_a, a_doc("A", ["HR"])) and not can_view(v_explicit_a, a_doc("A", ["FIN"]))
    opened_all = DocumentViewPermissions.model_validate({"rules": [{"who": {"roles": ["ADMIN"]}, "allowed_depts": "all"}], "hide_answers_citing_levels": []})
    assert can_view(reader(admin, opened_all, DEFAULT_ROLES).view, a_doc("B", ["FIN"]))
    assert not can_view(reader(admin, opened_all, DEFAULT_ROLES).view, a_doc("A", ["HR"]))
    company = default_reader(requester("전사 관리자")).view
    assert can_view(company, a_doc("A", ["HR"])) and can_view(company, a_doc("A", ["FIN"])) and can_view(company, a_doc("B", ["FIN"]))


def test_the_sql_always_carries_the_grade_a_condition():
    """부서만 봐도 막히는 사람에게도. 앞에 NOT 을 붙이는 자리가 있어 통째로 묶음."""
    staff, manager, admin = (default_reader(requester(who)).view for who in ("사원", "부서 관리자", "시스템 관리자"))
    assert view_sql(staff) == Sql("(d.allowed_depts && $?::text[] AND d.security_level <> 'A')", (["PUBLIC", "ALL_EMP", "HR"],))
    assert view_sql(admin, "x") == Sql("(x.allowed_depts && $?::text[] AND x.security_level <> 'A')", (["PUBLIC", "ALL_EMP", "HR"],))
    assert view_sql(manager) == Sql("(d.allowed_depts && $?::text[] AND (d.security_level <> 'A' OR d.allowed_depts && $?::text[]))", (["PUBLIC", "ALL_EMP", "HR"], ["HR"]))
    assert all(not_view_sql(v) == Sql("NOT ") + view_sql(v) for v in (staff, manager, admin))


def test_the_company_administrator_needs_no_condition():
    v = default_reader(requester("전사 관리자")).view
    assert view_sql(v) == Sql("TRUE") and not_view_sql(v) == Sql("NOT TRUE")
    assert view_sql(v.among(("ojt_guide",))) == view_sql(v.any_type()) == Sql("TRUE")
    assert default_reader(requester("전사 관리자").model_copy(update={"status": "PENDING"})).view == default_reader(requester("승인 전")).view


@pytest.mark.parametrize("actions, rows", WHAT.items(), ids=lambda value: value[0] if isinstance(value, tuple) else "")
@pytest.mark.parametrize("who", [who for who in VIEW if not who.startswith("겸직")])
def test_what_each_role_does_by_default(who, actions, rows):
    """회사가 아무것도 바꾸지 않았을 때. 볼 수 없는 문서는 관리도 검수도 못 하고, 예외는 시스템 관리자의 관리 목록과 검수뿐."""
    policy = DEFAULT_DOCUMENT_PERMISSIONS if actions[0] in get_args(ManageAction) else DEFAULT_UPLOAD_REVIEW_PERMISSIONS
    g = granted(default_reader(requester(who)), policy.rules)
    for action in map(Action, actions):
        docs = {cell: {"dept_owner": owner, "allowed_depts": depts, "security_level": level, "doc_type": "ojt_guide"} for cell, (owner, depts, level) in DOCUMENTS.items()}
        assert {cell for cell, doc in docs.items() if decide(g, action, doc, doc).allowed} == opened(does(rows, who)), action


@pytest.mark.parametrize("level, reason", [("A", "grade_a_denied"), ("B", "dept_forbidden")])
def test_an_unseen_document_is_hidden_with_the_reason_of_its_grade(level, reason):
    doc = {"dept_owner": "HR", "allowed_depts": ["LGL"], "security_level": level, "doc_type": "official_policy"}
    g = granted(default_reader(requester("부서 관리자")), DEFAULT_DOCUMENT_PERMISSIONS.rules)
    assert decide(g, Action.UNPUBLISH, doc) == Decision(False, reason, hidden=True)


def test_a_view_written_on_a_job_comes_back_the_same():
    for v in (Viewer((EVERY_DEPT,), None), Viewer((Group(("FIN", "PUBLIC"), None), Group(None, ("ojt_guide",))), ("FIN",), ("SLS",)), Viewer((Group(("PUBLIC",), None),), ())):
        assert restored_view(json.loads(json.dumps(stored_view(v)))) == v
