"""핵심 보호(`protection`)의 조건을 SQL 조각으로 옮겨 적음. 등급을 견주는 SQL 은 이 파일에만 둔다. `d` 는 문서 표의 별칭."""
from rag_shared.auth_context import AuthContext
from rag_shared.policy.protection import Shield, derive_shield, own_shield
from rag_shared.sql import Sql


def shield_sql(shield: Shield, d: str = "d") -> Sql:
    """이 사람이 지나갈 수 있는 문서."""
    if shield.depts is None:
        return Sql(f"{d}.security_level <> '{shield.grade}'")
    return Sql(f"({d}.security_level <> '{shield.grade}' OR {d}.allowed_depts && $?::text[])", (list(shield.depts),))


def shielded_sql(shield: Shield, d: str = "d") -> Sql:
    """`shield_sql` 의 반대: 보호 때문에 막히는 문서."""
    return Sql(f"{d}.security_level = '{shield.grade}' AND NOT ({d}.allowed_depts && $?::text[])", (list(shield.depts),))


def derivable_sql(d: str = "d") -> Sql:
    """ⓐ2 에 쓸 수 있는 문서(그래프의 출처 · 사전)."""
    return shield_sql(derive_shield(), d)


def not_outside_sql(ctx: AuthContext, d: str = "d") -> Sql:
    """소속 밖 A급이 아닌 문서(`is_outside` 의 반대). 소속 밖 A급을 관리자에게도 숨기는 사전 화면과 지정 검수자의 목록에 씀."""
    shield = own_shield(ctx)
    if not shield.depts:
        return derivable_sql(d)
    return Sql("NOT (") + shielded_sql(Shield(shield.grade, tuple(sorted(set(shield.depts)))), d) + Sql(")")
