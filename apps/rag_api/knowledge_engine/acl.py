"""열람 판정(설계 §2). 문서·청크를 읽는 SQL 은 모두 이 모듈의 조각을 `render` 로 넣습니다.

- `acl_predicate`: 현행 버전(`shared.current_version`) + 열람(검색·원문·그래프 출처 문서 등 기본)
- `visible_predicate`: 현행 조건을 뺀 열람(그래프 항목의 폐기 문서를 is_active=false 로 남길 때)
- `denied_predicate`: 볼 수 없는 현행 문서(직접 열기의 거부 판정)
- `hidden_predicate`: 그중 존재 공개 안내 대상(user·ACTIVE·비ADMIN)
- `usable_concepts`: 요청자에게 쓸 수 있는 사전 개념(경계 계약 2.7, 조건은 `rag_shared.concept_access`)

ADMIN 은 모든 문서를 보되, A급은 허용 부서에 자기 부서(소속·겸직)가 있을 때만 봅니다(14차 회신 2절 1번).
"""
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_shared.concept_access import usable_concept
from rag_shared.current_version import current_predicate
from rag_shared.policy.protection import Gate, Shield, derive_shield, read_shield
from rag_shared.policy.protection_sql import shield_sql
from rag_shared.sql import Sql, render  # noqa: F401 (바깥에서 acl 로 import 하는 이름을 그대로 둠)


def visible_set(ctx: AuthContext) -> list[str] | None:
    """열람 집합(계획 3.3). None 은 전체(ADMIN, 핵심 보호 조건 `read_shield` 를 따로 붙임)."""
    if ctx.restricted_versions is not None:
        return ["PUBLIC", "ALL_EMP"] if ctx.principal_type == "user" and ctx.status == "ACTIVE" else ["PUBLIC"]
    if ctx.principal_type == "system":
        return ["PUBLIC", "ALL_EMP"]
    if ctx.principal_type == "user" and ctx.status == "ACTIVE":
        if ctx.role == "ADMIN" and ctx.system_admin:
            return list(dict.fromkeys(["PUBLIC", "ALL_EMP", *ctx.extra_depts]))
        if ctx.role == "ADMIN":
            return None
        depts = [d for d in (ctx.dept_code, *ctx.extra_depts) if d]
        return list(dict.fromkeys(["PUBLIC", "ALL_EMP", *depts]))
    return ["PUBLIC"]  # 비로그인, 승인 전(PENDING·REVISION_REQ·REJECTED)


def active_packs(ctx: AuthContext, include_benchmark: bool) -> list[str]:
    return ["base", ctx.active_pack, *(["benchmark"] if include_benchmark else [])]


def _shield(ctx: AuthContext, depts: Sequence[str] | None, gate: Gate) -> Shield | None:
    """열람 집합(`depts`)과 함께 걸 핵심 보호 조건. 열람 집합이 있는 사람의 읽기는 그 집합이 이미 막아 None."""
    if gate is Gate.DERIVE:
        return derive_shield()
    if gate is not Gate.READ:  # 여기는 검색 · 답변 · 원문의 조건. 다른 갈래가 조용히 읽기로 풀리지 않게
        raise ValueError(f"{gate} has no search condition")
    return read_shield(ctx) if depts is None else None


def _read_scope(d, depts, versions):
    if versions is not None:
        # An explicit grant applies only to the exact reviewed revision.
        return Sql(f"(({d}.security_level IN ('C','D') AND {d}.allowed_depts && $?::text[])"
                   f" OR ({d}.security_level IN ('A','B') AND {d}.current_version_id = ANY($?::uuid[])))",
                   (list(depts), list(versions)))
    return Sql(f"{d}.allowed_depts && $?::text[]", (list(depts),))


def visible_predicate(ctx: AuthContext, packs: list[str], d: str = "d", *, gate: Gate) -> Sql:
    """현행 조건을 뺀 열람 조건(활성 팩·열람 집합). 폐기 문서도 "볼 수 있는지"만 볼 때(그래프 항목, 설계 §5).
    21·22차 회신: include_benchmark=false(benchmark 팩 미포함)이면 it_service·ecommerce 팩의 benchmark_reference 도 doc_type 으로 제외."""
    sql = Sql(f"{d}.knowledge_pack = ANY($?::text[])", (packs,))
    if "benchmark" not in packs:
        sql += Sql(f" AND {d}.doc_type <> 'benchmark_reference'")
    depts = visible_set(ctx)
    if depts is not None:
        sql += Sql(" AND ") + _read_scope(d, depts, ctx.restricted_versions)
    if (shield := _shield(ctx, depts, gate)) is not None:  # 검색·답변 근거·원문 보기·그래프 모두 이 조건
        sql += Sql(" AND ") + shield_sql(shield, d)
    return sql


def usable_concepts(ctx: AuthContext, concepts, packs: list[str]) -> list:
    """활성 팩의 개념 중 요청자에게 쓸 수 있는 것(순서 유지). 열람 집합은 문서와 같은 `visible_set`: 비로그인·승인 전은
    D급만, 승인 사용자는 C·D 와 소속·겸직 부서의 B급, ADMIN 은 B·C·D 전부. A급은 누구에게도 쓰지 않음."""
    depts = visible_set(ctx)
    return [c for c in concepts if c.knowledge_pack in packs and usable_concept(c, depts)]


@dataclass(frozen=True)
class AuthorizationScope:
    """요청자 불변 열람 권한 범위(P0-2). 재검색·필터 완화 과정에서 절대 확대하지 않습니다."""
    visible_depts: tuple[str, ...] | None  # None 은 전체(ADMIN)
    shield: Shield | None  # 핵심 보호 조건(`_shield`)
    packs: tuple[str, ...]
    today: date
    restricted_versions: tuple[UUID, ...] | None = None

    @property
    def exclude_benchmark_reference(self) -> bool:
        return "benchmark" not in self.packs


@dataclass(frozen=True)
class SearchCriteria:
    """사용자 검색 조건(축소 전용). AuthorizationScope 와 교집합(AND)으로만 결합합니다."""
    dept_filter: tuple[str, ...] = ()
    doc_types: tuple[str, ...] = ()
    doc_ids: tuple[str, ...] = ()


def authorization_scope(ctx: AuthContext, packs: Sequence[str], today: date, *,
                        gate: Gate) -> AuthorizationScope:
    """요청자 컨텍스트·활성 팩·기준일에서 불변 AuthorizationScope 를 생성하는 유일한 진입점."""
    depts = visible_set(ctx)
    return AuthorizationScope(
        restricted_versions=ctx.restricted_versions,
        visible_depts=None if depts is None else tuple(depts),
        shield=_shield(ctx, depts, gate),
        packs=tuple(packs),
        today=today,
    )


@dataclass(frozen=True)
class AccessFilter:
    """어댑터로 넘기는 불변 열람·범위 조합(`AuthorizationScope ∩ SearchCriteria`). 판정은 acl.py 에서 한 번 계산하고 어댑터는 번역만 합니다."""
    scope: AuthorizationScope
    criteria: SearchCriteria = SearchCriteria()

    @property
    def visible_depts(self) -> tuple[str, ...] | None:
        return self.scope.visible_depts

    @property
    def shield(self) -> Shield | None:
        return self.scope.shield

    @property
    def packs(self) -> tuple[str, ...]:
        return self.scope.packs

    @property
    def today(self) -> date:
        return self.scope.today

    @property
    def exclude_benchmark_reference(self) -> bool:
        return self.scope.exclude_benchmark_reference

    @property
    def dept_filter(self) -> tuple[str, ...]:
        return self.criteria.dept_filter

    @property
    def doc_types(self) -> tuple[str, ...]:
        return self.criteria.doc_types

    @property
    def doc_ids(self) -> tuple[str, ...]:
        return self.criteria.doc_ids


def access_filter(ctx: AuthContext, packs: Sequence[str], today: date, *,
                  dept_filter: Sequence[str] = (), doc_types: Sequence[str] = (),
                  doc_ids: Sequence[str] = (), gate: Gate) -> AccessFilter:
    """요청자 컨텍스트·활성 팩·기준일·추가 필터에서 불변 AccessFilter(`scope ∩ criteria`)를 만듭니다."""
    return AccessFilter(
        scope=authorization_scope(ctx, packs, today, gate=gate),
        criteria=SearchCriteria(tuple(dept_filter), tuple(doc_types), tuple(doc_ids)),
    )


def scope_predicate_sql(scope: AuthorizationScope, d: str = "d", v: str = "v") -> Sql:
    """AuthorizationScope 를 PG SQL 조각으로 번역합니다(현행 판 + 활성 팩 + 열람 집합)."""
    sql = current_predicate(scope.today, d, v) + Sql(f" AND {d}.knowledge_pack = ANY($?::text[])", (list(scope.packs),))
    if scope.exclude_benchmark_reference:
        sql += Sql(f" AND {d}.doc_type <> 'benchmark_reference'")
    if scope.visible_depts is not None:
        sql += Sql(" AND ") + _read_scope(d, scope.visible_depts, scope.restricted_versions)
    if scope.shield is not None:
        sql += Sql(" AND ") + shield_sql(scope.shield, d)
    return sql


def criteria_predicate_sql(criteria: SearchCriteria, d: str = "d") -> Sql:
    """SearchCriteria 를 축소 전용(AND) PG SQL 조각으로 번역합니다."""
    sql = Sql("")
    if criteria.dept_filter:
        sql += Sql(f" AND {d}.dept_owner = ANY($?::text[])", (list(criteria.dept_filter),))
    if criteria.doc_types:
        sql += Sql(f" AND {d}.doc_type = ANY($?::text[])", (list(criteria.doc_types),))
    if criteria.doc_ids:
        sql += Sql(f" AND {d}.doc_id = ANY($?::text[])", (list(criteria.doc_ids),))
    return sql


def predicate(flt: AccessFilter, d: str = "d", v: str = "v") -> Sql:
    """AccessFilter 를 PG SQL 조각으로 번역합니다(`scope ∩ criteria` 축소 전용)."""
    return scope_predicate_sql(flt.scope, d, v) + criteria_predicate_sql(flt.criteria, d)


def acl_predicate(ctx: AuthContext, packs: list[str], today: date, d: str = "d", v: str = "v", *,
                  gate: Gate) -> Sql:
    """문서 `d`·현행 버전 `v`(종료일이 `today` 이전이면 현행 아님, 4.1) 에 거는 조건. 청크는 `c.version_id = v.version_id` 로 붙입니다."""
    return predicate(access_filter(ctx, packs, today, gate=gate), d, v)


def denied_predicate(ctx: AuthContext, packs: list[str], today: date, d: str = "d", v: str = "v") -> Sql | None:
    """현행·활성 팩인데 요청자가 볼 수 없는 문서(직접 열기의 거부 판정, 설계 §2.3). ADMIN 은 None(A급을 못 열면 403 없이 404,
    감사는 원문 보기가 ADMIN_DENIED_SQL 로 따로 남김, 16차 회신 Doc 1 #1)."""
    depts = visible_set(ctx)
    if depts is None or ctx.restricted_versions is not None:
        return None
    bench = "" if "benchmark" in packs else f" AND {d}.doc_type <> 'benchmark_reference'"
    return current_predicate(today, d, v) + Sql(
        f" AND {d}.knowledge_pack = ANY($?::text[]){bench} AND NOT ({d}.allowed_depts && $?::text[])", (packs, depts))


def hidden_predicate(ctx: AuthContext, packs: list[str], today: date, d: str = "d", v: str = "v") -> Sql | None:
    """존재 공개 안내(설계 §3): 볼 수 없는 문서. 안내는 user·ACTIVE·비ADMIN 에게만 하므로 그 밖은 None."""
    if ctx.system_admin or not (ctx.principal_type == "user" and ctx.status == "ACTIVE"):
        return None
    return denied_predicate(ctx, packs, today, d, v)
