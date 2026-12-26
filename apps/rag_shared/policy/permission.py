"""권한 규칙: 누가 · 무엇을 · 어디까지 · 어떤 문서에. 회사가 설정으로 바꾸고, 볼 수 있는지(`document_view`)와 핵심 보호(`protection`)는 판정할 때 늘 함께 걸림.

- 흐름 코드는 행위(`Action`)만 말하고 역할 이름을 모른다. 목록의 SQL 은 `permission_sql`.
- 무엇이든 할 수 있는 문서는 보인다: 규칙마다 `browse` 가 있어, 권한을 열었는데 목록에서 막히는 일이 없다.
- 뒤 단계의 칸은 그 설정 키의 하위 모델에만 더한다. 공용 `Rule` 에 더하면 옛 앱이 저장된 값을 읽지 못한다.
"""
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints

from rag_shared.auth_context import AuthContext
from rag_shared.policy.document_view import Reader, can_view, passes_unseen
from rag_shared.policy.protection import Gate, denial_reason, needs_admin
from rag_shared.source_check import DEPT_CODE_MAX, DOC_TYPES, SECURITY_LEVELS

ALL_ROLES = ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
RoleName = Literal["ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE"]
DocType = Literal["official_policy", "standard_template", "ojt_guide", "benchmark_reference"]
SecurityLevel = Literal["A", "B", "C", "D"]
ScopeWord = Literal["all", "own_dept"]
ANY = ("*",)


class PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Action(StrEnum):
    BROWSE = "browse"  # 목록 · 상세 · 복원 작업 결과
    VIEW_REJECTIONS = "view_rejections"
    ABANDON = "abandon"
    UNPUBLISH = "unpublish"
    EXTEND = "extend"
    EXPIRE = "expire"
    VERIFY = "verify"
    SET_DISCOVERABLE = "set_discoverable"
    ROLLBACK = "rollback"
    REACTIVATE = "reactivate"
    UPDATE_ACL = "update_acl"
    CHANGE_OWNER = "change_owner"
    APPROVE = "approve"  # 승인이나 반려 가운데 하나라도 할 수 있으면 변경점을 봄
    REJECT = "reject"
    UPLOAD_NEW = "upload_new"
    UPLOAD_VERSION = "upload_version"
    CHANGE_DOC_TYPE = "change_doc_type"  # 새 판을 올리며
    PUBLISH_NEW = "publish_new"  # 올린 것을 검수 없이 게시
    PUBLISH_VERSION = "publish_version"


GATES: Mapping[Action, Gate] = {
    **dict.fromkeys((Action.BROWSE, Action.ABANDON, Action.UNPUBLISH, Action.EXTEND, Action.EXPIRE, Action.VERIFY,
                     Action.SET_DISCOVERABLE, Action.UPDATE_ACL, Action.CHANGE_OWNER), Gate.RECORD),
    **dict.fromkeys((Action.ROLLBACK, Action.REACTIVATE, Action.UPLOAD_VERSION, Action.PUBLISH_VERSION, Action.CHANGE_DOC_TYPE), Gate.HANDLE),
    **dict.fromkeys((Action.UPLOAD_NEW, Action.PUBLISH_NEW), Gate.CREATE),
    **dict.fromkeys((Action.VIEW_REJECTIONS, Action.APPROVE, Action.REJECT), Gate.REVIEW),
}
RESTORES = frozenset({Action.ROLLBACK, Action.REACTIVATE})
CHANGES = RESTORES | {Action.UPDATE_ACL, Action.CHANGE_OWNER}  # 문서의 종류 · 등급 · 소관을 바꿀 수 있어 바뀔 값도 물어야 하는 행위
# 판의 머리말이 문서와 다를 수 있어 그 값도 물어야 하는 행위. `CHANGES` 와 달리 A급이어도 전사 관리자만은 아님
JUDGED_WITH_VERSION = frozenset({Action.UPLOAD_VERSION, Action.PUBLISH_VERSION, Action.CHANGE_DOC_TYPE, Action.APPROVE, Action.REJECT})
UPLOADS: Mapping[str, Action] = {"new": Action.UPLOAD_NEW, "new_version": Action.UPLOAD_VERSION}  # 올리는 방식(mode) → 행위
PUBLISHES: Mapping[str, Action] = {"new": Action.PUBLISH_NEW, "new_version": Action.PUBLISH_VERSION}
JUDGED_AFTER = ("doc_type", "security_level")  # 바뀐 뒤의 값도 규칙과 견주는 칸
SCOPE_WORDS = ("all", "own_dept")


def check_unique(values: tuple[str, ...], field: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{field} must not contain duplicate values")


def listed(values: tuple[str, ...]) -> tuple[str, ...]:
    if not values:
        raise ValueError("must not be empty")
    if len(set(values)) != len(values):
        raise ValueError("must not contain duplicate values")
    if "*" in values and len(values) > 1:
        raise ValueError("'*' must be the only value")
    return values


def _dept_code(code: str) -> str:
    if code != code.strip() or "\x00" in code:
        raise ValueError("department codes must be trimmed and without NUL")
    if code in SCOPE_WORDS:  # 부서 이름으로 읽혀 아무 문서도 안 잡힘
        raise ValueError(f"'{code}' is a scope word, not a department code")
    return code


def _named_depts(codes: tuple[str, ...]) -> tuple[str, ...]:
    if codes == ANY:
        raise ValueError("use 'all' instead of ['*']")
    return codes


DeptCode = Annotated[str, StringConstraints(min_length=1, max_length=DEPT_CODE_MAX), AfterValidator(_dept_code)]
Depts = Annotated[tuple[DeptCode, ...], AfterValidator(listed)]
UserId = Annotated[str, StringConstraints(pattern=r"^(\*|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")]


class Who(PolicyModel):
    """세 칸이 모두 맞는 사람. 빈 목록은 모두에게 열리는 실수라 거부하고, 모두는 `*` 로 적음."""
    roles: Annotated[tuple[RoleName, ...], AfterValidator(listed)]
    depts: Depts = ANY  # 그 사람의 주 부서
    users: Annotated[tuple[UserId, ...], AfterValidator(listed)] = ANY


class Rule(PolicyModel):
    """`actions` 는 키마다 받는 행위가 달라 하위 모델이 정함. 여기서는 어느 문서까지인지만."""
    who: Who
    actions: tuple[str, ...]
    scope: ScopeWord | Annotated[Depts, AfterValidator(_named_depts)]  # 문서의 소관 부서와 견줌
    doc_types: Annotated[tuple[DocType, ...], AfterValidator(listed)] = DOC_TYPES
    security_levels: Annotated[tuple[SecurityLevel, ...], AfterValidator(listed)] = SECURITY_LEVELS


def own_dept(ctx: AuthContext) -> str | None:
    """`own_dept` 규칙이 견줄 부서. 비었거나 공백뿐이면 없음."""
    return ctx.dept_code if (ctx.dept_code or "").strip() else None


@dataclass(frozen=True)
class Granted:
    """한 사람에게 맞는 규칙만 추린 것."""
    who: Reader
    rules: tuple[Rule, ...]

    @property
    def ctx(self) -> AuthContext:
        return self.who.ctx

    @property
    def beyond_own_dept(self) -> bool:
        """자기 부서로 정하지 않은 규칙이 하나라도 있음."""
        return any(rule.scope != "own_dept" for rule in self.rules)

    @property
    def needs_dept(self) -> bool:
        """맞는 규칙이 모두 자기 부서까지인데 주 부서를 모름. 다른 규칙이 하나라도 있으면 그 규칙으로 일함."""
        if own_dept(self.ctx) is not None:
            return False
        return bool(self.rules) and not self.beyond_own_dept


class Decision(NamedTuple):
    allowed: bool
    reason: Literal["grade_a_denied", "dept_forbidden", "role_required"] | None = None  # 감사의 까닭
    hidden: bool = False  # 있다는 것도 알리지 않음


def hidden(level: Any) -> Decision:
    """볼 수 없는 문서나 판. `level` 은 그 등급."""
    return Decision(False, denial_reason(level), hidden=True)


def who_is(who: Who, ctx: AuthContext) -> bool:
    asked = ((who.roles, ctx.role), (who.depts, ctx.dept_code), (who.users, str(ctx.user_id)))
    return all(allowed == ANY or value in allowed for allowed, value in asked)


def granted(who: Reader, rules: Iterable[Rule]) -> Granted:
    ctx = who.ctx
    active = ctx.principal_type == "user" and ctx.status == "ACTIVE"
    return Granted(who, tuple(rule for rule in rules if active and who_is(rule.who, ctx)))


def permitted(g: Granted, *actions: Action) -> bool:
    """문서를 읽기 전: 이 가운데 하나라도 열린 문서가 있을 수 있는지."""
    return any(action in rule.actions for rule in g.rules for action in actions)


def _in_scope(rule: Rule, ctx: AuthContext, dept_owner: str) -> bool:
    if rule.scope == "all":
        return True
    if rule.scope == "own_dept":
        return own_dept(ctx) is not None and dept_owner == own_dept(ctx)
    return dept_owner in rule.scope


def _right_kind(rule: Rule, doc: Mapping[str, Any]) -> bool:
    return doc["doc_type"] in rule.doc_types and doc["security_level"] in rule.security_levels


def covers(rule: Rule, ctx: AuthContext, doc: Mapping[str, Any]) -> bool:
    """규칙의 "어디까지 · 어떤 문서"에 이 문서가 드는지."""
    return _in_scope(rule, ctx, doc["dept_owner"]) and _right_kind(rule, doc)


def only_dept_missing(g: Granted, action: Action, doc: Mapping[str, Any], then: Mapping[str, Any]) -> bool:
    """규칙이 막은 까닭이 소관 부서뿐인지: 종류와 등급은 지금 문서도 바뀔 문서도 맞음. 감사의 까닭을 가르는 데만 씀."""
    rules = [rule for rule in g.rules if action in rule.actions]
    return all(any(_right_kind(rule, now) for rule in rules) for now in (doc, {**doc, **then}))


class _Seen(NamedTuple):
    """한 문서를 한 번 보고 안 것. 행위마다 다시 셈하지 않음."""
    opened: frozenset[str]  # 규칙이 이 문서에 여는 행위
    level: str
    unseen: bool  # 볼 수 없는 문서
    needs_admin: bool


def _look(g: Granted, doc: Mapping[str, Any]) -> _Seen:
    opened = frozenset().union(*(rule.actions for rule in g.rules if covers(rule, g.ctx, doc)))
    level = doc["security_level"]
    return _Seen(opened, level, not can_view(g.who.view, doc), needs_admin(g.ctx, level))


def _reserved_for_admin(action: Action, now: _Seen, after: _Seen) -> bool:
    """등급 · 허용 부서 · 소관은 앞이나 뒤가 A급이면, 되돌리기 · 되살리기는 A급이 아니던 문서가 A급이 되면 ADMIN 만."""
    if action in RESTORES:
        return after.needs_admin and not now.needs_admin
    return action in CHANGES and any((now.needs_admin, after.needs_admin))


def _judge(g: Granted, action: Action, now: _Seen, after: _Seen) -> Decision:
    if now.unseen and not passes_unseen(GATES[action], g.ctx):
        return hidden(now.level)
    if _reserved_for_admin(action, now, after):
        return Decision(False, "grade_a_denied")
    return Decision(True) if action in now.opened & after.opened else Decision(False, "role_required")


def allowed_actions(g: Granted, doc: Mapping[str, Any], actions: Iterable[Action]) -> list[Action]:
    """`actions` 가운데 지금 문서에 할 수 있는 것(`decide(g, action, doc, doc)` 과 같음)."""
    seen = _look(g, doc)
    return [action for action in actions if _judge(g, action, seen, seen).allowed]


def decide(g: Granted, action: Action, doc: Mapping[str, Any], then: Mapping[str, Any] | None = None) -> Decision:
    """이 문서(소관 · 종류 · 등급 · 허용 부서)에 이 행위가 되는지.

    볼 수 있는지를 먼저 봄: 상세가 숨기는 문서는 어느 행위로 물어도 숨김. `then` 은 이 일로 바뀔 칸이고 `JUDGED_AFTER` 만 받음: 다른 칸은
    견주지 않으므로 오류를 냄. 규칙은 지금 문서와 바뀐 문서 둘 다에 맞아야 함. `CHANGES` 와 `JUDGED_WITH_VERSION` 은 꼭 넘겨야 함(아직 모르는 앞쪽 확인과 화면은 `doc` 을 그대로).
    볼 수 있는지는 지금 문서로만 봄: 되돌릴 판은 흐름이 그 판의 머리말로 따로 봄."""
    if then is None:
        if action in CHANGES | JUDGED_WITH_VERSION:
            raise ValueError(f"{action} needs the values it will write")
        then = doc
    if then is not doc and (unknown := set(then) - set(JUDGED_AFTER)):
        raise ValueError(f"changed values are not judged: {sorted(unknown)}")
    now = _look(g, doc)
    return _judge(g, action, now, now if then is doc else _look(g, {**doc, **then}))
