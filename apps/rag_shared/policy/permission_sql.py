"""권한 규칙(`permission`)과 볼 수 있는지(`document_view`)를 목록의 SQL 조각으로 옮겨 적음. `d` 는 문서 표의 별칭."""
from rag_shared.auth_context import AuthContext
from rag_shared.policy.document_view import Reader, passes_unseen, view_sql
from rag_shared.policy.permission import Granted, Rule
from rag_shared.policy.who import own_dept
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


def _seen_sql(who: Reader, d: str) -> list[Sql]:
    """문서 정보 갈래에서 볼 수 있어야 하는 조건. 볼 수 없어도 지나가는 사람이면 비어 있음."""
    return [] if passes_unseen(Gate.RECORD, who.ctx) else [view_sql(who.view, d)]


def visible_clauses(g: Granted, d: str = "d", *, protect: bool = True) -> list[Sql]:
    """규칙마다 보이는 문서의 조건(같은 것은 한 번). `protect=False` 는 읽은 뒤 `decide` 나 `blocks` 로 막고 감사를 남기는 자리만."""
    found: list[Sql] = []
    for rule in g.rules:
        if rule.scope == "own_dept" and own_dept(g.ctx) is None:
            continue
        parts = _covered_sql(rule, g.ctx, d) + (_seen_sql(g.who, d) if protect else [])
        clause = _joined(parts, " AND ") if parts else Sql("TRUE")
        clause = Sql("(") + clause + Sql(")") if len(parts) > 1 else clause
        if clause not in found:
            found.append(clause)
    return found


def any_of(clauses: list[Sql]) -> Sql:
    if Sql("TRUE") in clauses:
        return Sql("TRUE")
    return Sql("(") + _joined(clauses, " OR ") + Sql(")") if clauses else Sql("FALSE")
