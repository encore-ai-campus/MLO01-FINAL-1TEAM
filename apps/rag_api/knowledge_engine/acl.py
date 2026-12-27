"""열람 판정(설계 §2). 문서·청크를 읽는 SQL 은 모두 이 모듈의 조각을 `render` 로 넣습니다.

- `acl_predicate`: 현행 버전(`shared.current_version`) + 열람(검색·원문·그래프 출처 문서 등 기본)
- `visible_predicate`: 현행 조건을 뺀 열람(그래프 항목의 폐기 문서를 is_active=false 로 남길 때)
- `denied_predicate`: 볼 수 없는 현행 문서(직접 열기의 거부 판정)
- `hidden_predicate`: 그중 존재 공개 안내 · 골라 묻기의 거부 대상(user·ACTIVE)
- `usable_concepts`: 요청자에게 쓸 수 있는 사전 개념(경계 계약 2.7, 조건은 `rag_shared.concept_access`)

누가 어느 문서를 보는지는 `rag_shared.policy.document_view` 가 정하고, 여기는 현행·팩 조건을 더합니다.
"""
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from rag_api.auth.context import AuthContext
from rag_shared.account_state import granted_depts, usable
from rag_shared.concept_access import usable_concept
from rag_shared.current_version import current_predicate
from rag_shared.policy.document_view import Reader, Viewer, not_view_sql, view_sql
from rag_shared.policy.protection import Gate
from rag_shared.policy.protection_sql import derivable_sql
from rag_shared.source_check import DOC_TYPES
from rag_shared.sql import Sql, render  # noqa: F401 (바깥에서 acl 로 import 하는 이름을 그대로 둠)


def active_packs(ctx: AuthContext, include_benchmark: bool) -> list[str]:
    return ["base", ctx.active_pack, *(["benchmark"] if include_benchmark else [])]


def not_reference(d: str = "d") -> str:
    """외부 참고 사례가 아닌 문서."""
    return f"{d}.doc_type <> 'benchmark_reference'"


def _derives(gate: Gate) -> bool:
    """ⓐ2 갈래인지. 여기는 검색 · 답변 · 원문의 조건이라 다른 갈래가 조용히 읽기로 풀리지 않게 오류를 냄."""
    if gate not in (Gate.READ, Gate.DERIVE):
        raise ValueError(f"{gate} has no search condition")
    return gate is Gate.DERIVE


def _among(v: Viewer, packs: Collection[str]) -> Viewer:
    """이 팩들에서 찾는 종류만 본 범위: 외부 참고 사례는 benchmark 팩을 켤 때만 찾음."""
    return v.among(DOC_TYPES if "benchmark" in packs else tuple(kind for kind in DOC_TYPES if kind != "benchmark_reference"))


def _view(v: Viewer, packs: Collection[str], derive: bool, d: str) -> Sql:
    """그 사람의 열람 조건. ⓐ2 는 그 위에 A급을 누구에게도 쓰지 않음."""
    where = Sql(" AND ") + view_sql(_among(v, packs), d)
    return where + Sql(" AND ") + derivable_sql(d) if derive else where


def visible_predicate(who: Reader, packs: list[str], d: str = "d", *, gate: Gate) -> Sql:
    """현행 조건을 뺀 열람 조건(활성 팩·열람 집합). 폐기 문서도 "볼 수 있는지"만 볼 때(그래프 항목, 설계 §5).
    21·22차 회신: include_benchmark=false(benchmark 팩 미포함)이면 it_service·ecommerce 팩의 benchmark_reference 도 doc_type 으로 제외."""
    sql = Sql(f"{d}.knowledge_pack = ANY($?::text[])", (packs,))
    if "benchmark" not in packs:
        sql += Sql(f" AND {not_reference(d)}")
    return sql + _view(who.reads, packs, _derives(gate), d)


def usable_concepts(who: Reader, concepts, packs: list[str]) -> list:
    """활성 팩의 개념 중 요청자에게 쓸 수 있는 것(순서 유지). 판정은 문서와 같은 `can_view`: 비로그인·승인 전은
    D급만, 승인 사용자는 C·D 와 소속·겸직·한시로 열린 부서의 B급, ADMIN 은 B·C·D 전부. A급은 누구에게도 쓰지 않음."""
    v = who.reads
    return [c for c in concepts if c.knowledge_pack in packs and usable_concept(c, v)]


@dataclass(frozen=True)
class AuthorizationScope:
    """요청자 불변 열람 권한 범위(P0-2). 재검색·필터 완화 과정에서 절대 확대하지 않습니다."""
    viewer: Viewer
    derive: bool  # ⓐ2 갈래: 볼 수 있는 A급도 쓰지 않음
    packs: tuple[str, ...]
    today: date

    @property
    def exclude_benchmark_reference(self) -> bool:
        return "benchmark" not in self.packs


@dataclass(frozen=True)
class SearchCriteria:
    """사용자 검색 조건(축소 전용). AuthorizationScope 와 교집합(AND)으로만 결합합니다."""
    dept_filter: tuple[str, ...] = ()
    doc_types: tuple[str, ...] = ()
    doc_ids: tuple[str, ...] = ()


def authorization_scope(who: Reader, packs: Sequence[str], today: date, *,
                        gate: Gate) -> AuthorizationScope:
    """요청자 컨텍스트·활성 팩·기준일에서 불변 AuthorizationScope 를 생성하는 유일한 진입점."""
    return AuthorizationScope(
        viewer=who.reads,
        derive=_derives(gate),
        packs=tuple(packs),
        today=today,
    )


@dataclass(frozen=True)
class Account:
    """요청 처음에 읽은 요청자의 계정 줄과 그때 한시로 열려 있던 부서(`AuthContext.granted_depts`). 도중에 바뀌었는지는 이것과 견줌."""
    user_id: UUID
    role: str
    dept_code: str | None
    extra_depts: list[str]
    granted_depts: tuple[str, ...] = ()


@dataclass(frozen=True)
class AccessFilter:
    """어댑터로 넘기는 불변 열람·범위 조합(`AuthorizationScope ∩ SearchCriteria`). 판정은 acl.py 에서 한 번 계산하고 어댑터는 번역만 합니다."""
    scope: AuthorizationScope
    criteria: SearchCriteria = SearchCriteria()
    account: Account | None = None  # 있으면 이 계정이 지금도 같을 때만 드는 조건
    version_ids: tuple[UUID, ...] | None = None  # 이 조건에 드는 현행 판을 먼저 읽은 것. 후보를 찾을 때만 쓰고, 본문을 채울 때는 처음 조건을 다시 검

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


def access_filter(who: Reader, packs: Sequence[str], today: date, *,
                  dept_filter: Sequence[str] = (), doc_types: Sequence[str] = (),
                  doc_ids: Sequence[str] = (), gate: Gate) -> AccessFilter:
    """요청자 컨텍스트·활성 팩·기준일·추가 필터에서 불변 AccessFilter(`scope ∩ criteria`)를 만듭니다."""
    return AccessFilter(
        scope=authorization_scope(who, packs, today, gate=gate),
        criteria=SearchCriteria(tuple(dept_filter), tuple(doc_types), tuple(doc_ids)),
    )


def scope_predicate_sql(scope: AuthorizationScope, d: str = "d", v: str = "v") -> Sql:
    """AuthorizationScope 를 PG SQL 조각으로 번역합니다(현행 판 + 활성 팩 + 열람 집합)."""
    sql = current_predicate(scope.today, d, v) + Sql(f" AND {d}.knowledge_pack = ANY($?::text[])", (list(scope.packs),))
    if scope.exclude_benchmark_reference:
        sql += Sql(f" AND {not_reference(d)}")
    return sql + _view(scope.viewer, scope.packs, scope.derive, d)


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


def _same_account_sql(before: Account) -> Sql:
    """`before` 를 읽은 뒤 그 계정이 중지됐거나 이용 종료일이 지났거나 역할 · 주 부서 · 겸직이 바뀌었으면 거짓. 처음부터 쓸 수 없는 계정이어도 거짓.
    한시로 열린 부서는 하나라도 닫혔으면(거둠 · 자정이 지남) 거짓이고, 그사이 새로 열린 것은 답을 막지 않음."""
    return Sql(f" AND EXISTS (SELECT FROM user_account a WHERE a.user_id = $?::uuid AND {usable('a')} AND a.role = $?"
               " AND a.dept_code IS NOT DISTINCT FROM $? AND a.extra_depts @> $?::text[] AND a.extra_depts <@ $?::text[]"
               f" AND {granted_depts('a')} @> $?::text[])",
               (before.user_id, before.role, before.dept_code, before.extra_depts, before.extra_depts, list(before.granted_depts)))


def predicate(flt: AccessFilter, d: str = "d", v: str = "v") -> Sql:
    """AccessFilter 를 PG SQL 조각으로 번역합니다(`scope ∩ criteria` 축소 전용). 판의 번호를 먼저 읽었으면 그 번호로."""
    if flt.version_ids is not None:
        return Sql(f"{v}.version_id = ANY($?::uuid[])", (list(flt.version_ids),))
    where = scope_predicate_sql(flt.scope, d, v) + criteria_predicate_sql(flt.criteria, d)
    return where if flt.account is None else where + _same_account_sql(flt.account)


def acl_predicate(who: Reader, packs: list[str], today: date, d: str = "d", v: str = "v", *,
                  gate: Gate) -> Sql:
    """문서 `d`·현행 버전 `v`(종료일이 `today` 이전이면 현행 아님, 4.1) 에 거는 조건. 청크는 `c.version_id = v.version_id` 로 붙입니다."""
    return predicate(access_filter(who, packs, today, gate=gate), d, v)


def denied_predicate(who: Reader, packs: list[str], today: date, d: str = "d", v: str = "v") -> Sql:
    """현행·활성 팩인데 요청자가 볼 수 없는 문서(직접 열기의 거부 판정, 설계 §2.3). 모든 부서를 보는 사람도 못 보는 A급이 있어 누구에게나 같은 조건."""
    bench = "" if "benchmark" in packs else f" AND {not_reference(d)}"
    return current_predicate(today, d, v) + Sql(
        f" AND {d}.knowledge_pack = ANY($?::text[]){bench} AND ", (packs,)) + not_view_sql(_among(who.reads, packs), d)


def hidden_predicate(who: Reader, packs: list[str], today: date, d: str = "d", v: str = "v") -> Sql | None:
    """존재 공개 안내(설계 §3): 볼 수 없는 문서. 안내는 승인된 사용자(user·ACTIVE)에게만 하므로 그 밖은 None."""
    if not (who.ctx.principal_type == "user" and who.ctx.status == "ACTIVE"):
        return None
    return denied_predicate(who, packs, today, d, v)
