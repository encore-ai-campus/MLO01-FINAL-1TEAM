"""요청자의 역할을 이름으로 견주는 곳은 늘지 않는다(회사별 규칙 조립 2단계). 문서 관리는 회사 규칙(`policy.permission`)에만 묻는다.

글자가 아니라 코드 구조를 읽는다: 역할 이름(소문자 포함)이나 그것을 담은 이름(`ADMIN` · `ALL_ROLES`, 다른 이름으로 가져온 것과 이 파일에서 만든 것도)을 견주거나, 그것으로 고르는 식을 찾는다.
역할 이름이 없어도 `ctx.role` 을 무엇과든 견주면 찾는다: 설정의 역할 목록에 드는지만 보면 전사 관리자가 막힌다. 그런 물음은 모두 `who.has_role` 에 한다.
그 함수에 역할 이름을 바로 적은 자리도 찾는다: 설정의 목록이 아니라 코드가 역할을 정하는 것이라 회사가 바꾸지 못한다. `표.get(ctx.role)` · `표[ctx.role]` 과 `ctx.role` 을 이름에 담아 견주는 것도 같다.
못 잡는 모양: 다른 모듈에서 가져온 역할 목록(`ALL_ROLES` 밖), 새로 만든 `StrEnum`, `ctx.role.startswith(…)`, `isdisjoint` 같은 집합 연산, SQL 글 안의 역할, 이 목록에 이미 있는 식을 같은 파일에 한 번 더 쓰는 것, 이름을 바꿔 가져온 `has_role`,
`actor["role"]` 처럼 칸으로 꺼낸 역할, `rag_api/auth` 에서 `ACCOUNT_POLICY` 의 목록과 견주는 식(보안 담당의 파일뿐 아니라 우리 파일 `pack_reauth.py` 등에서도).
"""
import ast
import re
from collections.abc import Collection
from pathlib import Path

import pytest

APPS = Path(__file__).parents[2] / "apps"
ROLES = {"company_admin", "admin", "dept_manager", "employee", "new_hire"}
TALK = {"user", "assistant"}  # 대화의 말한 쪽(`turn.role`). 계정의 역할이 아님
KNOWN = {"ADMIN", "COMPANY_ADMIN", "ALL_ROLES"}  # 역할을 담아 내보내는 이름
# `rag_api/auth` 에서만 뺌: 보안 담당이 LOCAL 계정 관리에 쓰는 정책 객체의 목록과 견주는 식. 역할 이름을 바로 적은 식과 다른 검사는 그대로
ACCOUNT_POLICY_LIST = re.compile(r"[\w.]+ (not )?in ACCOUNT_POLICY\.\w+")
OWN_LINE = "이 사람의 역할에 적힌 줄을 설정에서 꺼냄. 이름을 견주지 않고, 없으면 닫힘"
VALUES, LIMITS = "저장할 값의 검사. 요청자를 보지 않음", "호출 한도 파일의 역할 이름. 권한이 아님"
# (파일, 식) → 역할을 견주어도 되는 이유. 새 줄을 더하기 전에 회사 규칙이나 `policy.protection` 이 정할 일인지 먼저 봄
ALLOWED = {
    ("rag_shared/auth_context.py", "ctx.role == 'ADMIN'"): "핵심 보호: 시스템 관리자는 겸직 부서를 갖지 않음. 회사가 바꿀 수 없음",
    ("rag_shared/policy/who.py", "ctx.role == COMPANY_ADMIN"): "전사 관리자이거나 이 역할들 가운데 하나인지 묻는 함수. 다른 자리는 모두 이것에 물음",
    ("rag_shared/policy/who.py", "ctx.role in roles"): "위와 같은 함수",
    ("rag_shared/policy/who.py", "role == COMPANY_ADMIN"): VALUES,
    ("rag_shared/policy_settings/account_permissions.py", "after == COMPANY_ADMIN"): "첫 전사 관리자를 정하는 길. 주려는 역할을 봄",
    ("rag_api/accounts/frame.py", "locked.role in SOLE_HOLDERS"): "마지막 전사 관리자 · 시스템 관리자를 지킴. 요청자가 아니라 바꿀 사람의 역할",
    ("rag_api/accounts/changes.py", "after == ADMIN"): "겸직이나 한시 열람이 있는 사람은 시스템 관리자가 되지 못함. 주려는 역할을 봄",
    ("rag_api/accounts/dept_access.py", "locked.role == ADMIN"): "시스템 관리자는 다른 부서를 받지 못함(25차 36줄). 요청자가 아니라 받을 사람의 역할",
    ("rag_api/accounts/people.py", "role != ADMIN"): "위와 같은 것을 화면의 버튼(`can`)에",
    ("rag_shared/policy_settings/roles.py", "key == COMPANY_ADMIN"): VALUES + ". 다른 부서 A급이 열리는 역할인지는 주고 거둘 역할을 봄",
    ("rag_shared/policy_settings/roles.py", "key != ADMIN"): VALUES,
    ("rag_shared/policy_settings/roles.py", "key in FIRST_ROLES"): VALUES,
    ("rag_shared/policy_settings/roles.py", "set(role.grade_a) <= set(FIRST_ROLES[key])"): VALUES,
    ("rag_shared/policy_settings/document_workflow_policy.py", "set(self.roles) != set(ALL_ROLES)"): VALUES,
    ("rag_shared/policy_settings/document_workflow_policy.py", "set(self.roles) <= set(ALL_ROLES)"): VALUES,
    ("rag_shared/policy_settings/upload_review_permissions.py", "role != 'ADMIN'"): VALUES,
    ("rag_api/accounts/changes.py", "after == locked.role"): "이미 그 역할이면 바꾸지 않음. 요청자가 아니라 바꿀 사람의 앞뒤 역할",
    ("rag_shared/policy/document_view.py", "has_role(who.ctx, (ADMIN,))"): "관리 목록과 열람 값의 예외: 시스템 관리자는 볼 수 없는 문서도 관리함(14차 37줄)",
    ("rag_shared/policy_settings/account_permissions.py", "has_role(ctx, (ADMIN,))"): "전사 관리자 계정이 하나도 없을 때 시스템 관리자가 한 명을 정하는 길. 회사가 바꿀 수 없음",
    ("rag_shared/policy/document_view.py", "roles.roles.get(ctx.role)"): OWN_LINE,
    ("rag_shared/policy_settings/roles.py", "self.roles.get(ctx.role)"): OWN_LINE,
    ("rag_shared/rate_limits.py", "ROLES.get(ctx.role, COMPANY_ROLE)"): LIMITS,
    ("rag_shared/rate_settings.py", "'employee' in actual"): LIMITS,
    ("rag_shared/rate_settings.py", "'upload' not in actual['employee']"): LIMITS,
}
FEATURE_FLOW = [*(APPS / "rag_api/adapters/rest" / name for name in ("deps.py", "admin_settings.py", "admin_audit.py", "admin_ontology.py", "admin_ontology_candidates.py", "admin_policies.py", "public.py")),
                *sorted((APPS / "rag_api/feedback").glob("*.py")), *(APPS / "rag_api/settings" / name for name in ("ontology_admin.py", "ontology_candidates.py", "packs.py", "policies.py")),
                APPS / "rag_api/audit/view.py", APPS / "rag_shared/policy/features.py"]
SHAPE_OR_NAME = {"deps.py": {"ctx.role"}, "public.py": {"ctx.role"}}  # 인증 결과의 모양 확인(`require_trusted_active`), 화면에 보일 역할의 이름(`name_of`)
DOCUMENT_FLOW = [*sorted((APPS / "rag_api/documents/admin").glob("*.py")),
                 *(APPS / "rag_api/adapters/rest" / name for name in ("admin_documents.py", "version_markdown.py"))]


def _names_a_role(node: ast.AST, names: set[str]) -> bool:
    return any((isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.lower() in ROLES)
               or (isinstance(n, ast.Name) and n.id in names) or (isinstance(n, ast.Attribute) and n.attr in KNOWN) for n in ast.walk(node))


def _is_role_value(node: ast.AST | None, names: set[str]) -> bool:
    """역할 이름이나 그 묶음(`frozenset({…})` 처럼 감싼 것도). 역할로 셈한 값은 아님."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("frozenset", "set", "tuple"):
        return any(_is_role_value(arg, names) for arg in node.args)
    return isinstance(node, (ast.Constant, ast.Name, ast.Attribute, ast.Tuple, ast.List, ast.Set, ast.Dict)) and _names_a_role(node, names)


def _is_account_role(node: ast.AST | None, held: Collection[str] = ()) -> bool:
    """`ctx.role` 그 자체: 꺼낸 것, 담은 이름, 글자를 바꾼 것(`.lower()`)."""
    if isinstance(node, ast.NamedExpr):
        return _is_account_role(node.value, held)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("lower", "upper", "strip", "casefold"):
        return _is_account_role(node.func.value, held)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        return len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and node.args[1].value == "role"
    return isinstance(node, ast.Attribute) and node.attr == "role" or isinstance(node, ast.Name) and node.id in held


def _assigned(tree: ast.AST) -> list[tuple[str, ast.AST]]:
    """(이름, 담은 값)."""
    pairs = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            pairs += [(target.id, node.value) for target in targets if isinstance(target, ast.Name)]
    return pairs


def _writes_a_role(node: ast.Call, names: set[str]) -> bool:
    """`has_role` 에 역할을 바로 적음: 글(회사가 만든 역할도)이나 역할을 담은 이름. 설정에서 읽은 목록은 아님."""
    if not (isinstance(node.func, ast.Name) and node.func.id == "has_role" or isinstance(node.func, ast.Attribute) and node.func.attr == "has_role"):
        return False
    given = [*node.args[1:], *(k.value for k in node.keywords)]
    literal = any(isinstance(e, ast.Constant) for arg in given if isinstance(arg, (ast.Tuple, ast.List, ast.Set)) for e in arg.elts)
    return literal or any(_is_role_value(arg, names) for arg in given)


def _compares_the_role(node: ast.Compare, held: Collection[str]) -> bool:
    sides = [node.left, *node.comparators]
    others = [side for side in sides if not _is_account_role(side, held)]
    return len(others) < len(sides) and not all(isinstance(side, ast.Constant) and (side.value is None or side.value in TALK) for side in others)


def role_checks(source: str) -> set[str]:
    tree = ast.parse(source)
    names = set(KNOWN)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names |= {alias.asname for alias in node.names if alias.asname and alias.name in KNOWN}
    for name, value in _assigned(tree):
        names |= {name} if _is_role_value(value, names) else set()
    held = {name for name, value in _assigned(tree) if _is_account_role(value)}
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and (_compares_the_role(node, held) or any(_names_a_role(side, names) for side in (node.left, *node.comparators))):
            found.add(ast.unparse(node))
        elif isinstance(node, ast.Subscript) and _is_account_role(node.slice, held):
            found.add(ast.unparse(node))
        elif isinstance(node, ast.Call) and _writes_a_role(node, names):
            found.add(ast.unparse(node))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and any(_is_account_role(a, held) for a in node.args) and (
                node.func.attr == "get" or _names_a_role(node.func.value, names)):
            found.add(ast.unparse(node))
        elif isinstance(node, ast.MatchValue) and _names_a_role(node.value, names):
            found.add(f"case {ast.unparse(node.value)}")
    return found


def test_role_names_are_compared_only_where_a_reason_is_written():
    found = {(str(path.relative_to(APPS)), check) for path in sorted(APPS.rglob("*.py")) if path.relative_to(APPS).parts[0] != "ui"
             for check in role_checks(path.read_text(encoding="utf-8"))
             if not (path.is_relative_to(APPS / "rag_api/auth") and ACCOUNT_POLICY_LIST.fullmatch(check))}
    assert not found - set(ALLOWED), "역할 이름을 견주는 식이 늘었음"
    assert not set(ALLOWED) - found, "없어진 식은 허용 목록에서도 지움"


def _looks_at_the_role(tree: ast.AST) -> list[str]:
    return [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "role"]


@pytest.mark.parametrize("path", DOCUMENT_FLOW + FEATURE_FLOW, ids=lambda p: p.name)
def test_management_never_looks_at_the_role(path):
    """역할을 변수에 담아 넘기는 것까지: 문서 관리와 관리 화면(신고 · 사전 · 감사 · 업무 팩 · 추천 질문 · 정책 설정)의 흐름 코드는 요청자의 역할을 읽지 않음."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    assert set(_looks_at_the_role(tree)) <= SHAPE_OR_NAME.get(path.name, set())
    assert not [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.lower() in ROLES]


@pytest.mark.parametrize("source", [
    "if ctx.role == 'ADMIN': pass", "ok = role in ('EMPLOYEE', 'NEW_HIRE')", "ok = ctx.role.lower() == 'admin'", "from rag_shared.policy import ADMIN as BOSS\nok = ctx.role != BOSS",
    "TEAM = ('ADMIN', 'DEPT_MANAGER')\nok = ctx.role in TEAM", "ok = {'ADMIN': 'all'}[ctx.role]", "ok = {'ADMIN': 'all'}.get(ctx.role)", "ok = policy.ADMIN == ctx.role",
    "TEAM = frozenset({'ADMIN', 'DEPT_MANAGER'})\nok = ctx.role in TEAM", "TEAM: tuple[str, ...] = ('ADMIN',)\nok = ctx.role in TEAM",
    "TEAM: frozenset[str] = frozenset(('ADMIN',))\nok = ctx.role in TEAM", "TEAM = tuple(set(['EMPLOYEE']))\nok = ctx.role not in TEAM",
    "match ctx.role:\n    case 'ADMIN': pass", "ok = ctx.role in request_policy(request, 'ontology_policy').change_requests.roles", "ok = who.ctx.role != other",
    "ok = has_role(ctx, (ADMIN, 'DEPT_MANAGER'))", "ok = has_role(ctx, ('DIVISION_HEAD',))", "ok = who.has_role(ctx, roles=['DIVISION_HEAD'])", "TEAM = ('ADMIN',)\nok = has_role(ctx, TEAM)",
    "ok = TABLE.get(ctx.role)", "ok = TABLE[ctx.role]", "mine = ctx.role\nok = mine == 'DIVISION_HEAD'", "mine = ctx.role.lower()\nok = mine in allowed",
    "ok = getattr(ctx, 'role') == 'DIVISION_HEAD'", "if (mine := ctx.role) != other: pass"])
def test_the_search_catches_other_ways_to_write_it(source):
    assert role_checks(source)


@pytest.mark.parametrize("source", ["ok = has_role(ctx, policy.ontology.roles)", "ok = has_role(ctx)", "name = roles.name_of(ctx.role)", "ok = ctx.role is None", "ok = turn.role == 'user'"])
def test_asking_the_one_function_is_not_a_comparison(source):
    assert not role_checks(source)
