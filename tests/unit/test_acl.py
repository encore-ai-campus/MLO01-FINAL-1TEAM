from datetime import date, datetime

import pytest

from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine.acl import (AccessFilter, AuthorizationScope, SearchCriteria, Sql, access_filter,
                                          acl_predicate, active_packs, authorization_scope, criteria_predicate_sql,
                                          denied_predicate, hidden_predicate, predicate, render, scope_predicate_sql,
                                          visible_predicate, visible_set)
from rag_shared.policy.protection import Gate, Shield

NOW = datetime(2026, 11, 21)
TODAY = date(2026, 11, 25)
# 현행 판 조건(shared.current_version.current_predicate): 종료일이 없거나 오늘 이후
CUR = "d.current_version_id = v.version_id AND v.version_status = 'active' AND (v.effective_to IS NULL OR v.effective_to >= $?)"


def ctx(principal="user", status=None, dept=None, extra=(), role=None, pack="it_service"):
    return AuthContext(principal_type=principal, status=status, dept_code=dept, extra_depts=list(extra), role=role,
                       active_pack=pack, snapshot_at=NOW)


# 계획 3.3 표의 모든 칸
@pytest.mark.parametrize("c, expected", [
    (ctx("anonymous"), ["PUBLIC"]),
    (ctx(status="PENDING", dept="HR", role="EMPLOYEE"), ["PUBLIC"]),
    (ctx(status="REVISION_REQ", dept="HR"), ["PUBLIC"]),
    (ctx(status="REJECTED", dept="HR"), ["PUBLIC"]),
    (ctx("system"), ["PUBLIC", "ALL_EMP"]),
    (ctx(status="ACTIVE", dept="HR", role="EMPLOYEE"), ["PUBLIC", "ALL_EMP", "HR"]),
    (ctx(status="ACTIVE", dept="FIN", extra=["HR", "FIN"], role="DEPT_MANAGER"), ["PUBLIC", "ALL_EMP", "FIN", "HR"]),
    (ctx(status="ACTIVE", dept="COMMON", role="ADMIN"), None),
    # 표 밖: 승인 전 ADMIN 역할·상태 없는 user 는 좁은 쪽
    (ctx(status="PENDING", role="ADMIN"), ["PUBLIC"]),
    (ctx(), ["PUBLIC"]),
])
def test_visible_set(c, expected):
    assert visible_set(c) == expected


def test_active_packs():
    assert active_packs(ctx(pack="ecommerce"), False) == ["base", "ecommerce"]
    assert active_packs(ctx(pack="ecommerce"), True) == ["base", "ecommerce", "benchmark"]


def test_acl_predicate_shape():
    p = acl_predicate(ctx(status="ACTIVE", dept="HR"), ["base", "it_service"], TODAY, gate=Gate.READ)
    assert p.text == (CUR + " AND d.knowledge_pack = ANY($?::text[])"
                      " AND d.doc_type <> 'benchmark_reference' AND d.allowed_depts && $?::text[]")
    assert p.args == (TODAY, ["base", "it_service"], ["PUBLIC", "ALL_EMP", "HR"])
    with_bm = acl_predicate(ctx(status="ACTIVE", dept="HR"), ["base", "it_service", "benchmark"], TODAY, gate=Gate.READ)
    assert with_bm.text == CUR + " AND d.knowledge_pack = ANY($?::text[]) AND d.allowed_depts && $?::text[]"
    assert with_bm.args == (TODAY, ["base", "it_service", "benchmark"], ["PUBLIC", "ALL_EMP", "HR"])
    admin = acl_predicate(ctx(status="ACTIVE", role="ADMIN"), ["base"], TODAY, d="x", v="y", gate=Gate.READ)
    # ADMIN: A급은 허용 부서에 자기 부서(소속·겸직)가 있을 때만(14차 회신 2절 1번)
    assert admin.text == (CUR.replace("d.", "x.").replace("v.", "y.") + " AND x.knowledge_pack = ANY($?::text[])"
                          " AND x.doc_type <> 'benchmark_reference'"
                          " AND (x.security_level <> 'A' OR x.allowed_depts && $?::text[])")
    assert admin.args == (TODAY, ["base"], [])  # 부서 없는 ADMIN 은 A급을 못 봄


def test_render_numbers_fragments_and_named_slots_in_order():
    where = Sql("a = $?", (1,)) + Sql(" AND b = $?", (2,))
    sql, args = render("SELECT 1 WHERE {where} AND q = {q} OR r = {q} LIMIT {k}", where=where, q="x", k=5)
    assert sql == "SELECT 1 WHERE a = $1 AND b = $2 AND q = $3 OR r = $3 LIMIT $4"
    assert args == [1, 2, "x", 5]
    sql, args = render("{hidden} AND {where} AND {ids}", hidden=Sql("h = $?", ("H",)), where=Sql("w = $?", ("W",)), ids=[1])
    assert (sql, args) == ("h = $1 AND w = $2 AND $3", ["H", "W", [1]])
    with pytest.raises(ValueError):
        render("{where}", where=Sql("a = $?"))


def test_render_keeps_other_braces():
    sql, args = render("SELECT '{}'::jsonb, '{a,b}'::text[], '{x}' WHERE {where} AND x = {q}", where=Sql("t = $?", (1,)), q="v")
    assert sql == "SELECT '{}'::jsonb, '{a,b}'::text[], '{x}' WHERE t = $1 AND x = $2"  # 정해진 이름만 바꿈
    assert args == [1, "v"]


def test_visible_predicate_has_no_current_condition():
    p = visible_predicate(ctx(status="ACTIVE", dept="HR"), ["base", "it_service"], gate=Gate.READ)
    assert p.text == ("d.knowledge_pack = ANY($?::text[]) AND d.doc_type <> 'benchmark_reference'"
                      " AND d.allowed_depts && $?::text[]")
    assert p.args == (["base", "it_service"], ["PUBLIC", "ALL_EMP", "HR"])
    with_bm = visible_predicate(ctx(status="ACTIVE", dept="HR"), ["base", "it_service", "benchmark"], gate=Gate.READ)
    assert with_bm.text == "d.knowledge_pack = ANY($?::text[]) AND d.allowed_depts && $?::text[]"
    admin = visible_predicate(ctx(status="ACTIVE", role="ADMIN", dept="COMMON", extra=["HR"]), ["base"], gate=Gate.READ)
    assert admin.text == ("d.knowledge_pack = ANY($?::text[]) AND d.doc_type <> 'benchmark_reference'"
                          " AND (d.security_level <> 'A' OR d.allowed_depts && $?::text[])")
    assert admin.args == (["base"], ["COMMON", "HR"])


@pytest.mark.parametrize("c", [ctx("anonymous"), ctx(status="PENDING", dept="HR"), ctx(status="REVISION_REQ", dept="HR"),
                               ctx(status="REJECTED", dept="HR"), ctx("system"), ctx(status="ACTIVE", role="ADMIN")])
def test_hidden_predicate_only_for_active_non_admin(c):
    assert hidden_predicate(c, ["base"], TODAY) is None


def test_hidden_predicate_shape():
    p = hidden_predicate(ctx(status="ACTIVE", dept="HR", extra=["FIN"]), ["base", "it_service"], TODAY)
    assert p.text == (CUR + " AND d.knowledge_pack = ANY($?::text[])"
                      " AND d.doc_type <> 'benchmark_reference' AND NOT (d.allowed_depts && $?::text[])")
    assert p.args == (TODAY, ["base", "it_service"], ["PUBLIC", "ALL_EMP", "HR", "FIN"])


@pytest.mark.parametrize("c, depts", [
    (ctx("anonymous"), ["PUBLIC"]), (ctx(status="PENDING", dept="HR"), ["PUBLIC"]), (ctx(status="REVISION_REQ", dept="HR"), ["PUBLIC"]),
    (ctx(status="REJECTED", dept="HR"), ["PUBLIC"]), (ctx("system"), ["PUBLIC", "ALL_EMP"]),
    (ctx(status="ACTIVE", dept="HR"), ["PUBLIC", "ALL_EMP", "HR"])])
def test_denied_predicate_covers_every_non_admin_requester(c, depts):
    """원문 보기의 거부 판정은 존재 공개 안내와 달리 비로그인·승인 전·system 도 "볼 수 없는 문서"를 가림. 안내 대상(ACTIVE)만 hidden 이 같은 조각."""
    p = denied_predicate(c, ["base", "it_service"], TODAY)
    assert p.text == (CUR + " AND d.knowledge_pack = ANY($?::text[])"
                      " AND d.doc_type <> 'benchmark_reference' AND NOT (d.allowed_depts && $?::text[])")
    assert p.args == (TODAY, ["base", "it_service"], depts)
    assert (hidden_predicate(c, ["base", "it_service"], TODAY) == p) is (c.principal_type == "user" and c.status == "ACTIVE")
    with_bm = denied_predicate(c, ["base", "it_service", "benchmark"], TODAY)
    assert with_bm.text == CUR + " AND d.knowledge_pack = ANY($?::text[]) AND NOT (d.allowed_depts && $?::text[])"


def test_denied_predicate_is_none_for_admin_and_honors_aliases():
    assert denied_predicate(ctx(status="ACTIVE", role="ADMIN"), ["base"], TODAY) is None
    assert denied_predicate(ctx("anonymous"), ["base"], TODAY, d="x", v="y").text.startswith(
        "x.current_version_id = y.version_id AND y.version_status = 'active' AND (y.effective_to IS NULL OR y.effective_to >= $?)")


def test_access_filter_derives_benchmark_exclusion_and_translates_to_sql():
    flt = access_filter(ctx(status="ACTIVE", dept="HR", extra=["FIN"]), ["base", "it_service"], TODAY,
                        dept_filter=("FIN",), doc_types=("official_policy",), doc_ids=("D1", "D2"), gate=Gate.READ)
    want_scope = AuthorizationScope(("PUBLIC", "ALL_EMP", "HR", "FIN"), None, ("base", "it_service"), TODAY)
    want_criteria = SearchCriteria(("FIN",), ("official_policy",), ("D1", "D2"))
    assert flt == AccessFilter(want_scope, want_criteria)
    assert flt.scope == want_scope and flt.criteria == want_criteria
    assert flt.exclude_benchmark_reference is True
    assert flt.visible_depts == ("PUBLIC", "ALL_EMP", "HR", "FIN")
    assert flt.dept_filter == ("FIN",) and flt.doc_types == ("official_policy",) and flt.doc_ids == ("D1", "D2")
    p = predicate(flt)
    assert p == scope_predicate_sql(want_scope) + criteria_predicate_sql(want_criteria)
    assert p.text == (CUR + " AND d.knowledge_pack = ANY($?::text[]) AND d.doc_type <> 'benchmark_reference'"
                      " AND d.allowed_depts && $?::text[] AND d.dept_owner = ANY($?::text[])"
                      " AND d.doc_type = ANY($?::text[]) AND d.doc_id = ANY($?::text[])")
    assert p.args == (TODAY, ["base", "it_service"], ["PUBLIC", "ALL_EMP", "HR", "FIN"],
                      ["FIN"], ["official_policy"], ["D1", "D2"])
    with_bm = access_filter(ctx(status="ACTIVE", dept="COMMON", extra=["HR"], role="ADMIN"),
                            ["base", "it_service", "benchmark"], TODAY, gate=Gate.READ)
    assert with_bm.visible_depts is None and with_bm.shield == Shield("A", ("COMMON", "HR"))
    assert with_bm.exclude_benchmark_reference is False
    assert predicate(with_bm) == acl_predicate(ctx(status="ACTIVE", dept="COMMON", extra=["HR"], role="ADMIN"),
                                               ["base", "it_service", "benchmark"], TODAY, gate=Gate.READ)
    assert access_filter(ctx("system"), ["base"], TODAY, gate=Gate.READ).visible_depts == ("PUBLIC", "ALL_EMP")
    assert access_filter(ctx(status="PENDING", dept="HR"), ["base"], TODAY, gate=Gate.READ).visible_depts == ("PUBLIC",)


def test_authorization_scope_is_immutable_and_criteria_only_narrows():
    scope = authorization_scope(ctx(status="ACTIVE", dept="FIN"), ["base", "it_service"], TODAY, gate=Gate.DERIVE)
    with pytest.raises(AttributeError):
        scope.visible_depts = None  # type: ignore[misc]
    narrowed = AccessFilter(scope, SearchCriteria(dept_filter=("HR",), doc_ids=("HR-1",)))
    base_sql = scope_predicate_sql(scope)
    full_sql = predicate(narrowed)
    assert full_sql.text.startswith(base_sql.text + " AND ")
    assert full_sql.args[:len(base_sql.args)] == base_sql.args
    assert " OR " not in criteria_predicate_sql(narrowed.criteria).text


def test_derive_gate_applies_to_predicate_visible_predicate_and_archive_where():
    from rag_api.contracts.search import ArchiveSearchRequest
    from rag_api.search.archive import archive_where

    hr = ctx(status="ACTIVE", dept="HR")
    admin = ctx(status="ACTIVE", dept="COMMON", extra=["HR"], role="ADMIN")

    hr_flt = access_filter(hr, ["base", "it_service"], TODAY, gate=Gate.DERIVE)
    assert hr_flt.shield == Shield("A", None)
    hr_pred = predicate(hr_flt)
    assert hr_pred.text == (CUR + " AND d.knowledge_pack = ANY($?::text[]) AND d.doc_type <> 'benchmark_reference'"
                            " AND d.allowed_depts && $?::text[] AND d.security_level <> 'A'")
    assert hr_pred.args == (TODAY, ["base", "it_service"], ["PUBLIC", "ALL_EMP", "HR"])
    assert hr_pred == acl_predicate(hr, ["base", "it_service"], TODAY, gate=Gate.DERIVE)
    assert archive_where(ArchiveSearchRequest(query="정산"), hr, TODAY) == hr_pred

    admin_flt = access_filter(admin, ["base", "it_service"], TODAY, gate=Gate.DERIVE)
    admin_pred = predicate(admin_flt)
    assert admin_pred.text == (CUR + " AND d.knowledge_pack = ANY($?::text[]) AND d.doc_type <> 'benchmark_reference'"
                               " AND d.security_level <> 'A'")
    assert admin_pred.args == (TODAY, ["base", "it_service"])
    assert admin_pred == acl_predicate(admin, ["base", "it_service"], TODAY, gate=Gate.DERIVE)
    assert archive_where(ArchiveSearchRequest(query="정산"), admin, TODAY) == admin_pred

    hr_vis = visible_predicate(hr, ["base", "it_service"], gate=Gate.DERIVE)
    assert hr_vis.text == ("d.knowledge_pack = ANY($?::text[]) AND d.doc_type <> 'benchmark_reference'"
                           " AND d.allowed_depts && $?::text[] AND d.security_level <> 'A'")
    assert hr_vis.args == (["base", "it_service"], ["PUBLIC", "ALL_EMP", "HR"])

    admin_vis = visible_predicate(admin, ["base", "it_service"], gate=Gate.DERIVE)
    assert admin_vis.text == ("d.knowledge_pack = ANY($?::text[]) AND d.doc_type <> 'benchmark_reference'"
                              " AND d.security_level <> 'A'")
    assert admin_vis.args == (["base", "it_service"],)
