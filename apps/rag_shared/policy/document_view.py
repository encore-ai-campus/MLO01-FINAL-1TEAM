"""이 사람이 이 문서를 볼 수 있나(APP · PIPE 공용). 검색 · 답변 · 원문 · 지난 판 · 용어 · 신고 · 관리 · 검수 · 올리기가 모두 여기에 묻는다.

- 파이썬 판정(`can_view`)과 그 SQL(`view_sql`)이 나란히 있다. 다른 파일은 부서를 문서의 열람 부서와 견주지 않는다.
- 갈래(`Gate`)마다 볼 수 없어도 지나가는 사람은 `passes_outside`. 누구에게도 쓰지 않는 ⓐ2 는 `protection.derivable` · `protection_sql`.
"""
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any

from rag_shared.auth_context import AuthContext
from rag_shared.policy.protection import ADMIN, GRADE_A, Gate, withheld
from rag_shared.source_check import SECURITY_LEVELS
from rag_shared.sql import Sql

GRADE_A_READERS = frozenset({ADMIN, "DEPT_MANAGER"})  # shortcut: A급이 열리는 역할은 코드에 고정(서비스 기획서 v2.0 46줄), 설정 `roles` 가 생기면 옮김


@dataclass(frozen=True)
class Viewer:
    """한 사람이 볼 수 있는 문서의 범위."""
    depts: tuple[str, ...] | None  # 문서의 열람 부서와 견줄 코드. None 은 모든 부서
    grade_a: tuple[str, ...]  # A급이 열리는 부서. 비면 A급을 못 봄

    def any_dept(self) -> "Viewer":
        """부서는 묻지 않고 A급만(사전 화면)."""
        return replace(self, depts=None)


def viewer(ctx: AuthContext) -> Viewer:
    if ctx.principal_type == "system":
        return Viewer(("PUBLIC", "ALL_EMP"), ())
    if not (ctx.principal_type == "user" and ctx.status == "ACTIVE"):
        return Viewer(("PUBLIC",), ())  # 비로그인, 승인 전(PENDING · REVISION_REQ · REJECTED)
    main = (ctx.dept_code,) if ctx.dept_code else ()
    if ctx.role == ADMIN:  # 겸직은 없음(계정 표의 CHECK). 있어도 넓어지지 않게 주 부서만
        return Viewer(None, main)
    own = tuple(dict.fromkeys((*main, *(d for d in ctx.extra_depts if d))))
    return Viewer(tuple(dict.fromkeys(("PUBLIC", "ALL_EMP", *own))), own if ctx.role in GRADE_A_READERS else ())


def can_view(v: Viewer, level: Any, allowed_depts: Collection[str]) -> bool:
    if v.depts is not None and set(v.depts).isdisjoint(allowed_depts):
        return False
    return not withheld(level) or not set(v.grade_a).isdisjoint(allowed_depts)


def version_level(meta: Mapping[str, Any], document_level: str) -> str:
    """그 판의 등급: 머리말 값, 읽었는데 없거나 A~D 밖이면 지금 문서의 등급(계약 1.2 · 4.14)."""
    level = meta.get("security_level")
    return level if level in SECURITY_LEVELS else document_level


def can_view_version(v: Viewer, meta: Mapping[str, Any], document_level: str) -> bool:
    """지난 판 · 대기 판의 머리말(`meta`)로 본 열람(5차 회신 2번, 계약 4.14). 머리말이 없거나 못 읽었거나(`{}`) 열람 부서가 글 목록이 아니면 누구에게나 닫힘.
    문서의 지금 값은 부르는 쪽이 따로 봄."""
    allowed = meta.get("allowed_depts")
    if not (isinstance(allowed, list) and all(isinstance(a, str) for a in allowed)):
        return False
    return can_view(v, version_level(meta, document_level), allowed)


def view_sql(v: Viewer, d: str = "d") -> Sql:
    """`can_view` 와 같은 조건. `d` 는 문서 표의 별칭. 앞에 `NOT` 을 붙여도 되게 괄호로 묶어 냄."""
    grade = Sql(f"{d}.security_level <> '{GRADE_A}'")
    if v.grade_a:
        grade = Sql("(") + grade + Sql(f" OR {d}.allowed_depts && $?::text[])", (list(v.grade_a),))
    if v.depts is None:
        return grade
    return Sql(f"({d}.allowed_depts && $?::text[] AND ", (list(v.depts),)) + grade + Sql(")")


def not_view_sql(v: Viewer, d: str = "d") -> Sql:
    """`view_sql` 의 반대: 볼 수 없는 문서. 부서와 A급을 함께 뒤집음."""
    return Sql("NOT ") + view_sql(v, d)


def _own_dept_manager(ctx: AuthContext, dept_owner: str | None) -> bool:
    return bool(ctx.dept_code) and ctx.role == "DEPT_MANAGER" and dept_owner == ctx.dept_code


def passes_outside(gate: Gate, ctx: AuthContext, dept_owner: str | None = None) -> bool:
    """소속 밖 A급이어도 이 갈래를 지나가는 사람인지. 읽기 · 파생(READ · DERIVE)은 지나갈 사람이 없어 표에 없음(KeyError)."""
    admin = ctx.role == ADMIN
    return {Gate.CREATE: True, Gate.HANDLE: False, Gate.REVIEW: admin, Gate.RECORD: admin or _own_dept_manager(ctx, dept_owner)}[gate]


def blocks(gate: Gate, ctx: AuthContext, doc: Mapping[str, Any]) -> bool:
    """이 갈래에서 문서(지금 등급 · 허용 부서 · 소관 부서)가 이 사람에게 막히는지."""
    passes = passes_outside(gate, ctx, doc["dept_owner"])
    return not passes and not can_view(viewer(ctx).any_dept(), doc["security_level"], doc["allowed_depts"])
