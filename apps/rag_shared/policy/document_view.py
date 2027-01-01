"""이 사람이 이 문서를 볼 수 있나(APP · PIPE 공용). 검색 · 답변 · 원문 · 지난 판 · 용어 · 신고 · 관리 · 검수 · 올리기가 모두 여기에 묻는다.

- 파이썬 판정(`can_view`)과 그 SQL(`view_sql`)이 나란히 있다. 다른 파일은 부서를 문서의 열람 부서와 견주지 않는다.
- 한시로 열린 부서(23차 121줄)는 읽기에만 듣는다: 읽는 자리는 `Reader.reads`, 관리 · 검수 · 올리기는 그 부서를 모르는 `Reader.view` 에 묻는다.
- 갈래(`Gate`)마다 볼 수 없어도 지나가는 사람은 `passes_unseen`. 누구에게도 쓰지 않는 ⓐ2 는 `protection.derivable` · `protection_sql`.
"""
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any

from rag_shared.auth_context import AuthContext
from rag_shared.policy.protection import ADMIN, GRADE_A, Gate, withheld
from rag_shared.policy.who import has_role, own_dept, who_is
from rag_shared.source_check import COMMON_DEPT, DOC_TYPES, SECURITY_LEVELS
from rag_shared.sql import Sql, joined
from rag_shared.version_header import header_or_empty

if TYPE_CHECKING:  # 설정의 등록부가 이 파일을 부름
    from rag_shared.policy_settings.document_view_permissions import DocumentViewPermissions
    from rag_shared.policy_settings.roles import RolesPolicy


@dataclass(frozen=True)
class Group:
    """함께 열리는 문서: 열람 부서가 `depts` 와 겹치고 종류가 `doc_types` 가운데 하나. None 은 모두."""
    depts: tuple[str, ...] | None
    doc_types: tuple[str, ...] | None


EVERY_DEPT = Group(None, None)


def _merged(rows: Iterable[tuple[tuple[str, ...] | None, tuple[str, ...] | None]], kinds: tuple[str, ...] = DOC_TYPES) -> tuple[Group, ...]:
    """(부서, 종류) 줄들을 묶음으로: 종류가 같은 줄은 부서를 합치고, `kinds` 를 모두 적은 줄은 종류를 가리지 않는 것과 같음."""
    found: dict[tuple[str, ...] | None, tuple[str, ...] | None] = {}
    for depts, doc_types in rows:
        asked = tuple(kind for kind in kinds if doc_types is None or kind in doc_types)
        if not asked or depts == ():
            continue
        key = None if asked == kinds else asked
        had = found.get(key, ())
        found[key] = None if depts is None or had is None else tuple(dict.fromkeys((*had, *depts)))
    if found.get(None, ()) is None:  # 모든 부서의 모든 종류. 다른 줄은 더 여는 것이 없음
        return (EVERY_DEPT,)
    return tuple(Group(depts, doc_types) for doc_types, depts in found.items())


@dataclass(frozen=True)
class Viewer:
    """한 사람이 볼 수 있는 문서의 범위."""
    groups: tuple[Group, ...]  # 하나라도 맞으면 닿음. 공개 문서의 묶음은 늘 있음
    grade_a: tuple[str, ...] | None  # A급이 열리는 부서. 비면 A급을 못 봄, None 은 모든 부서
    lent: tuple[str, ...] = ()  # 한시로 열린 부서: 종류를 가리지 않고 B급까지. `groups` 에 섞으면 A급의 문이 따로 열려 있던 사람에게 A급이 열림

    @property
    def every_dept(self) -> bool:
        """A급만 아니면 모두 볼 수 있는지."""
        return self.groups == (EVERY_DEPT,)

    @property
    def everything(self) -> bool:
        """A급까지 모든 문서를 볼 수 있는지."""
        return self.every_dept and self.grade_a is None

    @property
    def type_restricted(self) -> bool:
        """문서 종류가 제한된 보기 범위인지."""
        return not self.everything and any(g.doc_types is not None for g in self.groups)

    def any_type(self) -> "Viewer":
        """종류는 묻지 않고 부서와 A급만(출처 문서가 없는 용어)."""
        return replace(self, groups=_merged((g.depts, None) for g in self.groups))

    def among(self, kinds: tuple[str, ...]) -> "Viewer":
        """`kinds` 의 문서만 찾을 때의 범위: 그 종류를 모두 적은 규칙은 종류를 가리지 않는 것과 같아 SQL 이 짧아짐."""
        return replace(self, groups=_merged(((g.depts, g.doc_types) for g in self.groups), kinds))


def stored_view(v: Viewer) -> dict[str, Any]:
    """작업 행에 적어 둘 꼴(JSON). 누구의 것인지는 적지 않음."""
    return asdict(v)


def restored_view(stored: Mapping[str, Any]) -> Viewer:
    """`stored_view` 가 적은 것 → 접수한 때 그 사람이 볼 수 있던 범위."""
    def names(value):
        return None if value is None else tuple(value)
    return Viewer(tuple(Group(names(g["depts"]), names(g["doc_types"])) for g in stored["groups"]), names(stored["grade_a"]), tuple(stored.get("lent", ())))


def _codes(names: Iterable[str], ctx: AuthContext) -> tuple[str, ...]:
    """규칙에 적은 부서 이름을 이 사람의 부서 코드로."""
    mine = {"own_dept": (own_dept(ctx),), "extra_depts": ctx.extra_depts}
    return tuple(code for name in names for code in mine.get(name, (name,)) if code)


def other_dept(ctx: AuthContext, dept_owner: str) -> bool | None:
    """문서의 소관이 다른 업무 부서인지(열람 기록의 `other_dept`). 볼 수 있는지와는 상관없음. 전사 공통은 부서가 아님(서비스 기획서 v2.0 106줄).
    이 사람의 부서를 모르면(비로그인 · 시스템 토큰 · 부서가 없는 계정) None."""
    mine = _codes(("own_dept", "extra_depts"), ctx)
    return dept_owner not in (*mine, COMMON_DEPT) if mine else None


def _grade_a(ctx: AuthContext, roles: "RolesPolicy") -> tuple[str, ...] | None:
    """이 사람의 역할에 A급이 열리는 부서. 설정에 없는 역할은 못 봄(닫힘)."""
    role = roles.roles.get(ctx.role)
    if role is None:
        return ()
    return None if role.grade_a == "all" else tuple(dict.fromkeys(_codes(role.grade_a, ctx)))


def viewer(ctx: AuthContext, policy: "DocumentViewPermissions", roles: "RolesPolicy") -> Viewer:
    """회사 규칙에서 이 사람에게 맞는 줄을 모으고, A급의 문은 역할에서 읽음. 전사 관리자는 모든 문서. 사람이 아닌 토큰 · 비로그인 · 승인 전은 규칙과 상관없이 정해져 있음."""
    if ctx.principal_type == "system":
        return Viewer((Group(("PUBLIC", "ALL_EMP"), None),), ())
    if not (ctx.principal_type == "user" and ctx.status == "ACTIVE"):
        return Viewer((Group(("PUBLIC",), None),), ())  # 비로그인, 승인 전(PENDING · REVISION_REQ · REJECTED)
    if has_role(ctx):
        return Viewer((EVERY_DEPT,), None)
    rows = [(None if rule.allowed_depts == "all" else _codes(rule.allowed_depts, ctx), rule.doc_types) for rule in policy.rules if who_is(rule.who, ctx)]
    return Viewer(_merged([(("PUBLIC",), None), *rows]), _grade_a(ctx, roles))


@dataclass(frozen=True)
class Reader:
    """요청자, 그 사람이 볼 수 있는 문서의 범위, 역할이 하는 A급이 걸린 일. 요청마다 한 번 만들어 넘김."""
    ctx: AuthContext
    view: Viewer
    can: frozenset[str]  # `policy_settings.roles.Ability`

    @property
    def reads(self) -> Viewer:
        """읽기(검색 · 답변 · 원문 · 용어 · 신고의 인용)의 범위: 한시로 열린 부서까지."""
        return replace(self.view, lent=tuple(self.ctx.granted_depts))


def reader(ctx: AuthContext, policy: "DocumentViewPermissions", roles: "RolesPolicy") -> Reader:
    return Reader(ctx, viewer(ctx, policy, roles), roles.abilities(ctx))


def _reaches(group: Group, doc: Mapping[str, Any]) -> bool:
    if group.doc_types is not None and doc["doc_type"] not in group.doc_types:
        return False
    return group.depts is None or not set(group.depts).isdisjoint(doc["allowed_depts"])


def can_view(v: Viewer, doc: Mapping[str, Any]) -> bool:
    """`doc` 은 문서의 `security_level` · `allowed_depts` · `doc_type`. 종류를 모르면(None) 종류를 가리지 않는 묶음에만 듦."""
    reached = any(_reaches(group, doc) for group in v.groups)
    if withheld(doc["security_level"]):
        return reached and _opens_grade_a(v, doc)
    return reached or not set(v.lent).isdisjoint(doc["allowed_depts"])


def _opens_grade_a(v: Viewer, doc: Mapping[str, Any]) -> bool:
    return v.grade_a is None or not set(v.grade_a).isdisjoint(doc["allowed_depts"])


def version_level(meta: Mapping[str, Any], document_level: str) -> str:
    """그 판의 등급: 머리말 값, 읽었는데 없거나 A~D 밖이면 지금 문서의 등급(계약 1.2 · 4.14)."""
    level = meta.get("security_level")
    return level if level in SECURITY_LEVELS else document_level


def read_level(meta: Mapping[str, Any], document_level: str) -> str:
    """그 판의 글을 읽은 기록(`doc_view`)의 등급. 머리말을 못 읽으면(`{}`) 예전 등급을 모르므로 A."""
    return version_level(meta, document_level) if meta else GRADE_A


def version_doc_type(meta: Mapping[str, Any]) -> str | None:
    """그 판의 종류. 없거나 정해진 종류가 아니면 None(모름)."""
    kind = meta.get("doc_type")
    return kind if isinstance(kind, str) and kind in DOC_TYPES else None


def readable_depts(meta: Mapping[str, Any]) -> bool:
    """머리말의 열람 부서를 읽을 수 있는지: 글의 목록."""
    allowed = meta.get("allowed_depts")
    return isinstance(allowed, list) and all(isinstance(a, str) for a in allowed)


def can_view_version(v: Viewer, meta: Mapping[str, Any], document_level: str) -> bool:
    """지난 판 · 대기 판의 머리말(`meta`)로 본 열람(5차 회신 2번, 계약 4.14). 머리말이 없거나 못 읽었거나(`{}`) 열람 부서가 글 목록이 아니면 닫힘.
    모든 문서를 보는 범위면 머리말로 확인할 것이 없어 못 읽어도 엶. 문서의 지금 값은 부르는 쪽이 따로 봄."""
    if v.everything:
        return True
    if not readable_depts(meta):
        return False
    return can_view(v, {"security_level": version_level(meta, document_level), "allowed_depts": meta["allowed_depts"], "doc_type": version_doc_type(meta)})


def can_view_doc_and_version(v: Viewer, doc: Mapping[str, Any], head: str | None) -> bool:
    """문서의 지금 값과 판 머리말(`head`)을 둘 다 볼 수 있는지(반려 사유 등 판 자유 입력 글 공개용, 12-31 사용자, #237 검토 4)."""
    if not can_view(v, doc):
        return False
    if v.everything:
        return True
    return head is not None and can_view_version(v, header_or_empty(head), doc["security_level"])


def can_open_version(v: Viewer, row: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> bool:
    """문서의 지금 값은 이미 지난(`view_sql`) 행의 판을 열 수 있는지: 현행이면 그대로, 지난 판이면 머리말도 봄(5차 회신 2번).
    `row` 는 `is_current` · `security_level` · `head`(판의 앞 HEAD_CHARS 자). `meta` 는 부르는 쪽이 이미 읽은 머리말."""
    return row["is_current"] or can_view_version(v, header_or_empty(row["head"]) if meta is None else meta, row["security_level"])


def _group_sql(group: Group, d: str) -> Sql:
    parts = [] if group.depts is None else [Sql(f"{d}.allowed_depts && $?::text[]", (list(group.depts),))]
    if group.doc_types is not None:
        parts.append(Sql(f"{d}.doc_type = ANY($?::text[])", (list(group.doc_types),)))
    return joined(parts, " AND ")


def view_sql(v: Viewer, d: str = "d") -> Sql:
    """`can_view` 와 같은 조건. `d` 는 문서 표의 별칭. 앞에 `NOT` 을 붙여도 되게 괄호로 묶어 냄."""
    own = _own_sql(v, d)
    if not v.lent or v.every_dept:
        return own
    lent = Sql(f" OR {d}.security_level <> '{GRADE_A}' AND {d}.allowed_depts && $?::text[]", (list(v.lent),))
    return Sql("(CASE WHEN ") + own + lent + Sql(" THEN true ELSE false END)")  # CASE 인 까닭은 `_own_sql` 과 같음


def _own_sql(v: Viewer, d: str) -> Sql:
    """한시로 열린 부서를 뺀 범위."""
    grade = Sql(f"{d}.security_level <> '{GRADE_A}'")
    if v.grade_a is None:
        grade = Sql("TRUE")
    elif v.grade_a:
        grade = Sql("(") + grade + Sql(f" OR {d}.allowed_depts && $?::text[])", (list(v.grade_a),))
    if v.every_dept:
        return grade
    parts = [_group_sql(group, d) for group in v.groups]
    reach = parts[0] if len(parts) == 1 else Sql("CASE WHEN ") + joined(parts, " OR ") + Sql(" THEN true ELSE false END")  # 그냥 OR 이면 볼 수 있는 문서를 적게 어림해 찾기가 수백 ms 로 느려짐
    return Sql("(") + reach + Sql(" AND ") + grade + Sql(")")


def not_view_sql(v: Viewer, d: str = "d") -> Sql:
    """`view_sql` 의 반대: 볼 수 없는 문서. 부서 · 종류 · A급을 통째로 뒤집음."""
    return Sql("NOT ") + view_sql(v, d)


def passes_unseen(gate: Gate, who: Reader) -> bool:
    """볼 수 없는 문서라도 이 갈래를 지나가는 사람인지: 관리 목록(14차 37줄)의 시스템 관리자와 검수(19차 36줄)의 `review_a`, 그리고 전사 관리자. 부서 관리자는 소관이어도 아님(19차 39줄).
    읽기 · 파생(READ · DERIVE)은 지나갈 사람이 없어 표에 없음(KeyError)."""
    return {Gate.CREATE: True, Gate.HANDLE: False, Gate.REVIEW: "review_a" in who.can, Gate.RECORD: has_role(who.ctx, (ADMIN,))}[gate]


def blocks(gate: Gate, who: Reader, doc: Mapping[str, Any]) -> bool:
    """이 갈래에서 문서가 이 사람에게 막히는지."""
    return not passes_unseen(gate, who) and not can_view(who.view, doc)
