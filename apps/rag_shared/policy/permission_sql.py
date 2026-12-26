"""권한 규칙(`permission`)과 핵심 보호를 목록의 SQL 조각으로 옮겨 적음. `d` 는 문서 표의 별칭."""
from rag_shared.auth_context import AuthContext
from rag_shared.policy.document_view import passes_outside, view_sql, viewer
from rag_shared.policy.permission import Granted, Rule, own_dept
from rag_shared.policy.protection import Gate
from rag_shared.source_check import DOC_TYPES, SECURITY_LEVELS
from rag_shared.sql import Sql


def _joined(parts: list[Sql], word: str) -> Sql:
    out = parts[0]
    for part in parts[1:]:
        out = out + Sql(word) + part
    return out


def _covered_sql(rule: Rule, ctx: AuthContext, d: str) -> list[Sql]:
    """`permission.covers` 와 같은 조건. 가리지 않는 칸은 적지 않음."""
    parts = []
    if rule.scope == "own_dept":
        parts.append(Sql(f"{d}.dept_owner = $?", (ctx.dept_code,)))
    elif rule.scope != "all":
        parts.append(Sql(f"{d}.dept_owner = ANY($?::text[])", (list(rule.scope),)))
    if set(rule.doc_types) != set(DOC_TYPES):
        parts.append(Sql(f"{d}.doc_type = ANY($?::text[])", (list(rule.doc_types),)))
    if set(rule.security_levels) != set(SECURITY_LEVELS):
        parts.append(Sql(f"{d}.security_level = ANY($?::text[])", (list(rule.security_levels),)))
    return parts


def _protected_sql(rule: Rule, ctx: AuthContext, d: str) -> list[Sql]:
    """문서 정보 갈래의 보호. 규칙의 모든 문서를 지나갈 사람이면 비어 있음."""
    if passes_outside(Gate.RECORD, ctx):
        return []
    owner = passes_outside(Gate.RECORD, ctx, ctx.dept_code)  # 소관 문서면 지나감
    if owner and rule.scope == "own_dept":
        return []
    outside = view_sql(viewer(ctx).any_dept(), d)
    return [Sql("(") + outside + Sql(f" OR {d}.dept_owner = $?)", (ctx.dept_code,)) if owner else outside]


def visible_clauses(g: Granted, d: str = "d", *, protect: bool = True) -> list[Sql]:
    """규칙마다 보이는 문서의 조건(같은 것은 한 번). `protect=False` 는 읽은 뒤 `decide` 나 `blocks` 로 막고 감사를 남기는 자리만."""
    found: list[Sql] = []
    for rule in g.rules:
        if rule.scope == "own_dept" and own_dept(g.ctx) is None:
            continue
        parts = _covered_sql(rule, g.ctx, d) + (_protected_sql(rule, g.ctx, d) if protect else [])
        clause = _joined(parts, " AND ") if parts else Sql("TRUE")
        clause = Sql("(") + clause + Sql(")") if len(parts) > 1 else clause
        if clause not in found:
            found.append(clause)
    return found


def any_of(clauses: list[Sql]) -> Sql:
    if Sql("TRUE") in clauses:
        return Sql("TRUE")
    return Sql("(") + _joined(clauses, " OR ") + Sql(")") if clauses else Sql("FALSE")
