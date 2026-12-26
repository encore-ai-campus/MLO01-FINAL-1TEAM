import asyncio
from dataclasses import replace
from datetime import date, datetime
from uuid import UUID

import pytest

from readers import default_reader, sees
from rag_api.auth.context import AuthContext
from rag_api.knowledge_engine import pg_backend
from rag_api.knowledge_engine.acl import (AccessFilter, AuthorizationScope, SearchCriteria, Sql, access_filter,
                                          acl_predicate, active_packs, authorization_scope, criteria_predicate_sql,
                                          denied_predicate, hidden_predicate, predicate, render, scope_predicate_sql,
                                          visible_predicate)
from rag_shared.policy.document_view import not_view_sql, view_sql
from rag_shared.policy.protection import Gate

NOW = datetime(2026, 11, 21)
TODAY = date(2026, 11, 25)
# 현행 판 조건(shared.current_version.current_predicate): 종료일이 없거나 오늘 이후
CUR = "d.current_version_id = v.version_id AND v.version_status = 'active' AND (v.effective_to IS NULL OR v.effective_to >= $?)"


def ctx(principal="user", status=None, dept=None, extra=(), role=None, pack="it_service"):
    return AuthContext(principal_type=principal, status=status, dept_code=dept, extra_depts=list(extra), role=role,
                       active_pack=pack, snapshot_at=NOW)


NO_BENCH = " AND d.doc_type <> 'benchmark_reference'"
PACK = " AND d.knowledge_pack = ANY($?::text[])"
DERIVED = Sql(" AND d.security_level <> 'A'")


def seen(c, d="d"):
    """그 사람의 열람 조건. 글은 `test_document_view`, 고르는 문서는 `test_document_view_db` 가 봄."""
    return Sql(" AND ") + view_sql(default_reader(c).view, d)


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
def test_departments_a_viewer_is_compared_with(c, expected):
    assert default_reader(c).view.groups == sees(expected).groups


def test_active_packs():
    assert active_packs(ctx(pack="ecommerce"), False) == ["base", "ecommerce"]
    assert active_packs(ctx(pack="ecommerce"), True) == ["base", "ecommerce", "benchmark"]


def test_acl_predicate_shape():
    hr, admin = ctx(status="ACTIVE", dept="HR"), ctx(status="ACTIVE", role="ADMIN")
    base = Sql(CUR + PACK, (TODAY, ["base", "it_service"]))
    assert acl_predicate(default_reader(hr), ["base", "it_service"], TODAY, gate=Gate.READ) == base + Sql(NO_BENCH) + seen(hr)
    with_bm = acl_predicate(default_reader(hr), ["base", "it_service", "benchmark"], TODAY, gate=Gate.READ)
    assert with_bm == Sql(CUR + PACK, (TODAY, ["base", "it_service", "benchmark"])) + seen(hr)
    aliased = acl_predicate(default_reader(admin), ["base"], TODAY, d="x", v="y", gate=Gate.READ)
    assert aliased == Sql((CUR + PACK + NO_BENCH).replace("d.", "x.").replace("v.", "y."), (TODAY, ["base"])) + seen(admin, "x")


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
    packs = ["base", "it_service"]
    for c in (ctx(status="ACTIVE", dept="HR"), ctx(status="ACTIVE", role="ADMIN", dept="COMMON")):
        assert visible_predicate(default_reader(c), packs, gate=Gate.READ) == Sql(PACK[5:] + NO_BENCH, (packs,)) + seen(c)
        assert visible_predicate(default_reader(c), [*packs, "benchmark"], gate=Gate.READ) == Sql(PACK[5:], ([*packs, "benchmark"],)) + seen(c)


@pytest.mark.parametrize("c", [ctx("anonymous"), ctx(status="PENDING", dept="HR"), ctx(status="REVISION_REQ", dept="HR"),
                               ctx(status="REJECTED", dept="HR"), ctx("system"), ctx(status="ACTIVE", role="ADMIN")])
def test_hidden_predicate_only_for_active_non_admin(c):
    assert hidden_predicate(default_reader(c), ["base"], TODAY) is None


@pytest.mark.parametrize("c", [ctx("anonymous"), ctx(status="PENDING", dept="HR"), ctx(status="REVISION_REQ", dept="HR"), ctx(status="REJECTED", dept="HR"),
                               ctx("system"), ctx(status="ACTIVE", dept="HR"), ctx(status="ACTIVE", dept="HR", extra=["FIN"])])
def test_denied_predicate_covers_every_non_admin_requester(c):
    """원문 보기의 거부 판정은 존재 공개 안내와 달리 비로그인·승인 전·system 도 "볼 수 없는 문서"를 가림. 안내 대상(ACTIVE)만 hidden 이 같은 조각."""
    packs, hidden = ["base", "it_service"], Sql(" AND ") + not_view_sql(default_reader(c).view)
    p = denied_predicate(default_reader(c), packs, TODAY)
    assert p == Sql(CUR + PACK + NO_BENCH, (TODAY, packs)) + hidden
    assert (hidden_predicate(default_reader(c), packs, TODAY) == p) is (c.principal_type == "user" and c.status == "ACTIVE")
    assert denied_predicate(default_reader(c), [*packs, "benchmark"], TODAY) == Sql(CUR + PACK, (TODAY, [*packs, "benchmark"])) + hidden


def test_denied_predicate_is_none_for_admin_and_honors_aliases():
    assert denied_predicate(default_reader(ctx(status="ACTIVE", role="ADMIN")), ["base"], TODAY) is None
    assert denied_predicate(default_reader(ctx("anonymous")), ["base"], TODAY, d="x", v="y").text.startswith(
        "x.current_version_id = y.version_id AND y.version_status = 'active' AND (y.effective_to IS NULL OR y.effective_to >= $?)")


def test_access_filter_derives_benchmark_exclusion_and_translates_to_sql():
    who, packs = ctx(status="ACTIVE", dept="HR", extra=["FIN"]), ["base", "it_service"]
    flt = access_filter(default_reader(who), packs, TODAY, dept_filter=("FIN",), doc_types=("official_policy",), doc_ids=("D1", "D2"), gate=Gate.READ)
    want_scope = AuthorizationScope(default_reader(who).view, False, ("base", "it_service"), TODAY)
    want_criteria = SearchCriteria(("FIN",), ("official_policy",), ("D1", "D2"))
    assert flt == AccessFilter(want_scope, want_criteria)
    assert flt.exclude_benchmark_reference is True
    assert flt.dept_filter == ("FIN",) and flt.doc_types == ("official_policy",) and flt.doc_ids == ("D1", "D2")
    p = predicate(flt)
    assert p == scope_predicate_sql(want_scope) + criteria_predicate_sql(want_criteria)
    assert p == acl_predicate(default_reader(who), packs, TODAY, gate=Gate.READ) + Sql(
        " AND d.dept_owner = ANY($?::text[]) AND d.doc_type = ANY($?::text[]) AND d.doc_id = ANY($?::text[])", (["FIN"], ["official_policy"], ["D1", "D2"]))
    admin = ctx(status="ACTIVE", dept="COMMON", role="ADMIN")
    with_bm = access_filter(default_reader(admin), [*packs, "benchmark"], TODAY, gate=Gate.READ)
    assert with_bm.exclude_benchmark_reference is False
    assert predicate(with_bm) == acl_predicate(default_reader(admin), [*packs, "benchmark"], TODAY, gate=Gate.READ)


def test_versions_read_first_replace_the_whole_condition():
    flt = access_filter(default_reader(ctx(status="ACTIVE", dept="HR")), ["base"], TODAY, doc_types=("ojt_guide",), gate=Gate.READ)
    found = replace(flt, version_ids=(UUID(int=1),))
    assert predicate(found, v="y") == Sql("y.version_id = ANY($?::uuid[])", ([UUID(int=1)],))
    assert predicate(replace(flt, version_ids=())).args == ([],)  # 볼 수 있는 것이 없으면 아무것도 안 나옴


@pytest.mark.parametrize("few, settings", [(True, ("hnsw.iterative_scan = 'relaxed_order'", "enable_indexscan = off")), (False, ("hnsw.iterative_scan = 'relaxed_order'",))])
def test_a_meaning_search_by_version_does_not_walk_the_index(monkeypatch, few, settings):
    seen = []

    async def fetch(pool, given, template, **params):
        seen.append(tuple(given))
        return []
    monkeypatch.setattr(pg_backend, "_fetch_with", fetch)
    flt = access_filter(default_reader(ctx(status="ACTIVE", dept="HR")), ["base"], TODAY, gate=Gate.READ)
    asyncio.run(pg_backend.PgVectorIndex(None).search(replace(flt, version_ids=(UUID(int=1),)) if few else flt, [0.0], 5))
    assert seen == [settings]


def test_authorization_scope_is_immutable_and_criteria_only_narrows():
    scope = authorization_scope(default_reader(ctx(status="ACTIVE", dept="FIN")), ["base", "it_service"], TODAY, gate=Gate.DERIVE)
    with pytest.raises(AttributeError):
        scope.viewer = sees(None, ())  # type: ignore[misc]
    narrowed = AccessFilter(scope, SearchCriteria(dept_filter=("HR",), doc_ids=("HR-1",)))
    base_sql = scope_predicate_sql(scope)
    full_sql = predicate(narrowed)
    assert full_sql.text.startswith(base_sql.text + " AND ")
    assert full_sql.args[:len(base_sql.args)] == base_sql.args
    assert " OR " not in criteria_predicate_sql(narrowed.criteria).text


def test_derive_gate_applies_to_predicate_visible_predicate_and_archive_where():
    from rag_api.contracts.search import ArchiveSearchRequest
    from rag_api.search.archive import archive_where

    packs = ["base", "it_service"]
    for who in (ctx(status="ACTIVE", dept="HR"), ctx(status="ACTIVE", dept="COMMON", role="ADMIN")):
        flt = access_filter(default_reader(who), packs, TODAY, gate=Gate.DERIVE)
        assert flt.scope.derive
        assert predicate(flt) == acl_predicate(default_reader(who), packs, TODAY, gate=Gate.READ) + DERIVED
        assert predicate(flt) == acl_predicate(default_reader(who), packs, TODAY, gate=Gate.DERIVE) == archive_where(ArchiveSearchRequest(query="정산"), default_reader(who), TODAY)
        assert visible_predicate(default_reader(who), packs, gate=Gate.DERIVE) == visible_predicate(default_reader(who), packs, gate=Gate.READ) + DERIVED
