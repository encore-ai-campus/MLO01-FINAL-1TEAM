"""등록된 규정 충돌 쌍: 어느 쪽이 부서 세칙이고, 어느 쪽을 따르며, 화면과 LLM 에 무엇이라고 적는지. 답변 · 원문 화면 · 관리 화면이 모두 여기에 묻는다.

- 전사 규정과 부서 세칙을 가르는 판정은 `department_rule` 하나다. 소관 부서는 관리하는 곳이지 적용되는 곳이 아니라, 전 직원에게 열린 규정끼리는
  소관이 달라도 가르지 않는다(사용자 12-28).
- 우선순위는 쌍마다 정한 값이 먼저고, 비었으면 회사의 `document_conflicts.priority`(기본 부서 세칙: 서비스 기획서 v2.0 65줄). 짐작해 고르지 않는다.
"""
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from typing import Literal, NamedTuple

from rag_shared.policy.protection import department_only
from rag_shared.policy_settings.answer_texts import AnswerTexts
from rag_shared.policy_settings.document_conflicts import Priority
from rag_shared.source_check import COMMON_DEPT

PairPriority = Literal["document", "ask_owner", "each_own"]  # 쌍마다 정한 값. DB CHECK chk_knowledge_assertion_condition_object 와 같음
ARROW = " ↔ "  # `clause_pair` 의 자기 조항과 상대 조항 사이
NOBODY = "문서 관리 부서"  # 두 문서가 모두 전사 공통이라 물어볼 부서가 없을 때


@dataclass(frozen=True)
class Side:
    """쌍의 한쪽 문서."""
    doc_id: str
    title: str
    dept_owner: str
    security_level: str
    allowed_depts: tuple[str, ...]

    @property
    def closed(self) -> bool:
        """전 직원에게 열리지 않은 문서(부서 한정)."""
        return department_only(self.security_level)

    @property
    def applies_to(self) -> tuple[str, ...]:
        """이 세칙이 적용되는 부서. 소관이 열람 부서에 들면 그 부서만: 다른 열람 부서의 이름은 읽는 사람에게 새로 알리지 않음."""
        return self.allowed_depts if self.closed and self.dept_owner not in self.allowed_depts else (self.dept_owner,)


@dataclass(frozen=True)
class Pair:
    """`sides[0]` 에서 본 쌍. 조항은 `sides` 와 같은 차례."""
    sides: tuple[Side, Side]
    clauses: tuple[str, str] = ("", "")
    priority: PairPriority | None = None
    priority_doc_id: str | None = None

    @property
    def doc_ids(self) -> frozenset[str]:
        return frozenset(side.doc_id for side in self.sides)

    @property
    def clause_pair(self) -> str:
        return ARROW.join(self.clauses) if any(self.clauses) else ""


class Ruling(NamedTuple):
    kind: PairPriority
    doc_id: str | None = None  # 우선하는 문서. `document` 일 때만


class Policy(NamedTuple):
    """보이는 글을 만드는 회사 설정."""
    default: Priority
    texts: AnswerTexts
    departments: Mapping[str, str]  # 부서 코드 → 표시 이름

    def names(self, codes: Iterable[str]) -> str:
        return " · ".join(dict.fromkeys(self.departments.get(code, code) for code in codes))


def split_clauses(clause_pair: str) -> tuple[str, str]:
    own, _, other = clause_pair.partition(ARROW)
    return own, other


def department_rule(a: Side, b: Side) -> Side | None:
    """둘 가운데 부서 세칙. 한쪽만 전사 공통 소관이면 다른 쪽, 아니면 한쪽만 부서 한정일 때 그쪽. 가를 수 없으면 None."""
    for is_rule in (lambda side: side.dept_owner != COMMON_DEPT, lambda side: side.closed):
        found = [side for side in (a, b) if is_rule(side)]
        if len(found) == 1:
            return found[0]
    return None


def company_first(a: Side, b: Side) -> tuple[Side, Side]:
    """늘 같은 차례: 전사 규정 먼저, 가를 수 없으면 문서 번호 순."""
    return tuple(sorted((a, b), key=lambda side: (side == department_rule(a, b), side.doc_id)))


def can_be_each_own(a: Side, b: Side) -> bool:
    """`each_own` 으로 정할 수 있는 쌍인지: 소관이 서로 다르고 어느 쪽도 전사 공통이 아님(전사 규정은 모두에게 적용됨)."""
    return a.dept_owner != b.dept_owner and COMMON_DEPT not in (a.dept_owner, b.dept_owner)


def share_readers(a: Side, b: Side) -> bool:
    """두 문서를 함께 볼 수 있는 부서가 있는지. 없으면 둘 다 지켜야 하는 사람이 없음."""
    return not (a.closed and b.closed) or not set(a.allowed_depts).isdisjoint(b.allowed_depts)


def rule_on(pair: Pair, default: Priority) -> Ruling:
    a, b = pair.sides
    if pair.priority == "document":
        return Ruling("document", pair.priority_doc_id)
    if pair.priority == "ask_owner":
        return Ruling("ask_owner")
    if pair.priority == "each_own" and can_be_each_own(a, b) or pair.priority is None and not share_readers(a, b):
        return Ruling("each_own")
    if pair.priority == "each_own" and a.dept_owner == b.dept_owner:  # 정한 뒤에 소관이 같아짐
        return Ruling("ask_owner")
    rule = department_rule(a, b)
    if rule is None or default == "ask_owner":
        return Ruling("ask_owner")
    chosen = rule if default == "department" else next(side for side in pair.sides if side is not rule)
    return Ruling("document", chosen.doc_id)


def guidance(pair: Pair, policy: Policy) -> tuple[str | None, str]:
    """(우선하는 문서, 안내하는 글)."""
    ruling, (a, b), texts = rule_on(pair, policy.default), company_first(*pair.sides), policy.texts
    if ruling.kind == "document":
        chosen = a if a.doc_id == ruling.doc_id else b
        return ruling.doc_id, texts.conflict_priority.format(title=chosen.title, dept_name=policy.names([chosen.dept_owner]))
    if ruling.kind == "each_own":
        return None, texts.conflict_each_own.format(title=a.title, dept_name=policy.names(a.applies_to),
                                                    other_title=b.title, other_dept_name=policy.names(b.applies_to))
    owners = [side.dept_owner for side in (a, b) if side.dept_owner != COMMON_DEPT]
    return None, texts.conflict_ask_owner.format(dept_names=policy.names(owners) or NOBODY)


def card(pair: Pair, policy: Policy) -> dict:
    """화면의 충돌 카드(`contracts.qa.ConflictClause`)."""
    source, target = pair.sides
    doc_id, text = guidance(pair, policy)
    return {"source_doc_id": source.doc_id, "target_doc_id": target.doc_id, "target_title": target.title, "clause_pair": pair.clause_pair,
            "priority_rule": text, "priority_doc_id": doc_id}


def for_llm(pair: Pair, policy: Policy) -> dict:
    """LLM 의 `<CONFLICT_RULES>` 한 항목: 조항을 그 문서에 붙여 보냄."""
    clauses = {side.doc_id: clause for side, clause in zip(pair.sides, pair.clauses)}
    return {"regulations": [{"title": side.title, "dept_name": policy.names([side.dept_owner]), "clause": clauses[side.doc_id]}
                            for side in company_first(*pair.sides)],
            "priority_rule": guidance(pair, policy)[1]}


def to_show(graph: Mapping[str, Iterable[Pair]], base: Set[str], present: Set[str]) -> dict[frozenset, Pair]:
    """R2(qa 계획 3.6, 7차 회신 3절): 근거 문서의 쌍 가운데 낼 것. 부서 세칙이 근거(`present`)에 있거나 그 부서가 기준 부서(`base`)일 때.
    전사와 세칙을 가를 수 없는 쌍은 늘. 양쪽 문서가 모두 근거에 있으면 한 장, 전사 규정(없으면 번호가 앞인 문서)의 항목."""
    shown: dict[frozenset, Pair] = {}
    for pair in (pair for pairs in graph.values() for pair in pairs):
        rule = department_rule(*pair.sides)
        if rule is not None and rule.doc_id not in present and base.isdisjoint({rule.dept_owner, *(rule.allowed_depts if rule.closed else ())}):
            continue
        if pair.doc_ids not in shown or company_first(*pair.sides)[0] == pair.sides[0]:
            shown[pair.doc_ids] = pair
    return shown
