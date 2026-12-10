"""열람 판정(설계 §2). 문서·청크를 읽는 SQL 은 모두 이 모듈의 조각을 `render` 로 넣습니다.

- `acl_predicate`: 현행 버전(`shared.current_version`) + 열람(검색·원문·그래프 출처 문서 등 기본)
- `visible_predicate`: 현행 조건을 뺀 열람(그래프 항목의 폐기 문서를 is_active=false 로 남길 때)
- `denied_predicate`: 볼 수 없는 현행 문서(직접 열기의 거부 판정)
- `hidden_predicate`: 그중 존재 공개 안내 대상(user·ACTIVE·비ADMIN)
- `usable_concepts`: 요청자에게 쓸 수 있는 사전 개념(경계 계약 2.7, 조건은 `rag_shared.concept_access`)

ADMIN 은 모든 문서를 보되, A급은 허용 부서에 자기 부서(소속·겸직)가 있을 때만 봅니다(14차 회신 2절 1번).
"""
from datetime import date

from rag_api.auth.context import AuthContext
from rag_shared.concept_access import usable_concept
from rag_shared.current_version import current_predicate
from rag_shared.sql import Sql, render  # noqa: F401 (바깥에서 acl 로 import 하는 이름을 그대로 둠)


def visible_set(ctx: AuthContext) -> list[str] | None:
    """열람 집합(계획 3.3). None 은 전체(ADMIN, A급 조건은 visible_predicate 가 따로 붙임)."""
    if ctx.principal_type == "system":
        return ["PUBLIC", "ALL_EMP"]
    if ctx.principal_type == "user" and ctx.status == "ACTIVE":
        if ctx.role == "ADMIN":
            return None
        depts = [d for d in (ctx.dept_code, *ctx.extra_depts) if d]
        return list(dict.fromkeys(["PUBLIC", "ALL_EMP", *depts]))
    return ["PUBLIC"]  # 비로그인, 승인 전(PENDING·REVISION_REQ·REJECTED)


def active_packs(ctx: AuthContext, include_benchmark: bool) -> list[str]:
    return ["base", ctx.active_pack, *(["benchmark"] if include_benchmark else [])]


def visible_predicate(ctx: AuthContext, packs: list[str], d: str = "d") -> Sql:
    """현행 조건을 뺀 열람 조건(활성 팩·열람 집합). 폐기 문서도 "볼 수 있는지"만 볼 때(그래프 항목, 설계 §5).
    21·22차 회신: include_benchmark=false(benchmark 팩 미포함)이면 it_service·ecommerce 팩의 benchmark_reference 도 doc_type 으로 제외."""
    sql = Sql(f"{d}.knowledge_pack = ANY($?::text[])", (packs,))
    if "benchmark" not in packs:
        sql += Sql(f" AND {d}.doc_type <> 'benchmark_reference'")
    depts = visible_set(ctx)
    if depts is not None:
        sql += Sql(f" AND {d}.allowed_depts && $?::text[]", (depts,))
    else:  # ADMIN: A급은 허용 부서에 자기 부서가 있을 때만(검색·답변 근거·원문 보기·그래프 모두 이 조건)
        own = [x for x in (ctx.dept_code, *ctx.extra_depts) if x]
        sql += Sql(f" AND ({d}.security_level <> 'A' OR {d}.allowed_depts && $?::text[])", (own,))
    return sql


def usable_concepts(ctx: AuthContext, concepts, packs: list[str]) -> list:
    """활성 팩의 개념 중 요청자에게 쓸 수 있는 것(순서 유지). 열람 집합은 문서와 같은 `visible_set`: 비로그인·승인 전은
    D급만, 승인 사용자는 C·D 와 소속·겸직 부서의 B급, ADMIN 은 B·C·D 전부. A급은 누구에게도 쓰지 않음."""
    depts = visible_set(ctx)
    return [c for c in concepts if c.knowledge_pack in packs and usable_concept(c, depts)]


def acl_predicate(ctx: AuthContext, packs: list[str], today: date, d: str = "d", v: str = "v") -> Sql:
    """문서 `d`·현행 버전 `v`(종료일이 `today` 이전이면 현행 아님, 4.1) 에 거는 조건. 청크는 `c.version_id = v.version_id` 로 붙입니다."""
    return current_predicate(today, d, v) + Sql(" AND ") + visible_predicate(ctx, packs, d)


def denied_predicate(ctx: AuthContext, packs: list[str], today: date, d: str = "d", v: str = "v") -> Sql | None:
    """현행·활성 팩인데 요청자가 볼 수 없는 문서(직접 열기의 거부 판정, 설계 §2.3). ADMIN 은 None(A급을 못 열면 403 없이 404,
    감사는 원문 보기가 ADMIN_DENIED_SQL 로 따로 남김, 16차 회신 Doc 1 #1)."""
    depts = visible_set(ctx)
    if depts is None:
        return None
    bench = "" if "benchmark" in packs else f" AND {d}.doc_type <> 'benchmark_reference'"
    return current_predicate(today, d, v) + Sql(
        f" AND {d}.knowledge_pack = ANY($?::text[]){bench} AND NOT ({d}.allowed_depts && $?::text[])", (packs, depts))


def hidden_predicate(ctx: AuthContext, packs: list[str], today: date, d: str = "d", v: str = "v") -> Sql | None:
    """존재 공개 안내(설계 §3): 볼 수 없는 문서. 안내는 user·ACTIVE·비ADMIN 에게만 하므로 그 밖은 None."""
    if not (ctx.principal_type == "user" and ctx.status == "ACTIVE"):
        return None
    return denied_predicate(ctx, packs, today, d, v)
