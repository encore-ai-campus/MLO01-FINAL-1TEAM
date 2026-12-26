"""요청자의 역할을 이름으로 견주는 곳은 늘지 않는다(회사별 규칙 조립 2단계). 문서 관리는 회사 규칙(`policy.permission`)에만 묻는다.

글자가 아니라 코드 구조를 읽는다: 역할 이름(소문자 포함)이나 그것을 담은 이름(`ADMIN` · `ALL_ROLES`, 다른 이름으로 가져온 것과 이 파일에서 만든 것도)을 견주거나, 그것으로 고르는 식을 찾는다.
설정 값의 역할 목록에 `ctx.role` 이 드는지 보는 것은 이름을 모르므로 세지 않는다.
못 잡는 모양: 다른 모듈에서 가져온 역할 목록(`ALL_ROLES` 밖), 새로 만든 `StrEnum`, `ctx.role.startswith(…)`, `isdisjoint` 같은 집합 연산, SQL 글 안의 역할.
"""
import ast
from pathlib import Path

import pytest

APPS = Path(__file__).parents[2] / "apps"
ROLES = {"admin", "dept_manager", "employee", "new_hire"}
KNOWN = {"ADMIN", "ALL_ROLES"}  # 역할을 담아 내보내는 이름
OJT, SETTINGS_ADMIN = "추천 질문(OJT) 관리는 3단계가 옮김", "정책 편집 · 팩은 전사 관리자에 고정(규칙을 잘못 저장해도 되돌릴 수 있게)"
VALUES, LIMITS = "저장할 값의 검사. 요청자를 보지 않음", "호출 한도 파일의 역할 이름. 권한이 아님"
# (파일, 식) → 역할을 견주어도 되는 이유. 새 줄을 더하기 전에 회사 규칙이나 `policy.protection` 이 정할 일인지 먼저 봄
ALLOWED = {
    ("rag_api/adapters/rest/deps.py", "ctx.role not in ('ADMIN', 'DEPT_MANAGER')"): OJT,
    ("rag_api/adapters/rest/deps.py", "ctx.role == 'DEPT_MANAGER'"): OJT,
    ("rag_api/adapters/rest/deps.py", "ctx.role != ADMIN"): SETTINGS_ADMIN,
    ("rag_api/adapters/rest/admin_settings.py", "ctx.role != 'ADMIN'"): SETTINGS_ADMIN,
    ("rag_api/settings/ojt.py", "ctx.role == 'ADMIN'"): OJT,
    ("rag_api/settings/ojt.py", "ctx.role != 'ADMIN'"): OJT,
    ("rag_pipeline/ingestion.py", "ctx.role != 'ADMIN'"): "남이 올린 작업의 조회는 3단계가 옮김",
    ("rag_shared/auth_context.py", "ctx.role == 'ADMIN'"): "핵심 보호: 시스템 관리자는 겸직 부서를 갖지 않음. 회사가 바꿀 수 없음",
    ("rag_shared/policy/document_view.py", "ctx.role == ADMIN"): "문서 보기: 시스템 관리자의 범위와, 볼 수 없어도 지나가는 갈래",
    ("rag_shared/policy/document_view.py", "ctx.role in GRADE_A_READERS"): "문서 보기: A급이 열리는 역할. 설정 `roles` 가 옮김",
    ("rag_shared/policy/document_view.py", "ctx.role == 'DEPT_MANAGER'"): "핵심 보호: 소관 부서 관리자",
    ("rag_shared/policy/protection.py", "ctx.role != ADMIN"): "핵심 보호: A급의 열람 값은 시스템 관리자만 바꿈",
    ("rag_shared/policy_settings/admin_features.py", "role != ADMIN"): VALUES,
    ("rag_shared/policy_settings/document_workflow_policy.py", "set(self.roles) != set(ALL_ROLES)"): VALUES,
    ("rag_shared/policy_settings/document_workflow_policy.py", "set(self.roles) <= set(ALL_ROLES)"): VALUES,
    ("rag_shared/policy_settings/upload_review_permissions.py", "role != 'ADMIN'"): VALUES,
    ("rag_shared/rate_limits.py", "ROLES.get(ctx.role)"): LIMITS,
    ("rag_shared/rate_settings.py", "'employee' in actual"): LIMITS,
    ("rag_shared/rate_settings.py", "'upload' not in actual['employee']"): LIMITS,
}
# 읽은 뒤에 소속 밖 A급을 막고 감사를 남기는 자리. 그 밖은 SQL 이 뺌
UNPROTECTED = {"common.py:_fetch_reviewed", "common.py:_fetch_managed", "queries.py:get_document", "queries.py:get_version_diff",
               "restore.py:get_restore_job", "markdown.py:get_version_markdown"}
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


def role_checks(source: str) -> set[str]:
    tree = ast.parse(source)
    names = set(KNOWN)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names |= {alias.asname for alias in node.names if alias.asname and alias.name in KNOWN}
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and _is_role_value(node.value, names):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names |= {target.id for target in targets if isinstance(target, ast.Name)}
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and any(_names_a_role(side, names) for side in (node.left, *node.comparators)):
            found.add(ast.unparse(node))
        elif isinstance(node, ast.Subscript) and ast.unparse(node.slice).endswith(".role") and _names_a_role(node.value, names):
            found.add(ast.unparse(node))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and any(ast.unparse(a).endswith(".role") for a in node.args) and _names_a_role(node.func.value, names):
            found.add(ast.unparse(node))
        elif isinstance(node, ast.MatchValue) and _names_a_role(node.value, names):
            found.add(f"case {ast.unparse(node.value)}")
    return found


def test_role_names_are_compared_only_where_a_reason_is_written():
    found = {(str(path.relative_to(APPS)), check) for path in sorted(APPS.rglob("*.py")) if path.relative_to(APPS).parts[0] != "ui"
             for check in role_checks(path.read_text(encoding="utf-8"))}
    assert not found - set(ALLOWED), "역할 이름을 견주는 식이 늘었음"
    assert not set(ALLOWED) - found, "없어진 식은 허용 목록에서도 지움"


@pytest.mark.parametrize("path", DOCUMENT_FLOW, ids=lambda p: p.name)
def test_document_management_never_looks_at_the_role(path):
    """역할을 변수에 담아 넘기는 것까지: 문서 관리의 흐름 코드는 요청자의 역할을 읽지 않음."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    assert not [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "role"]
    assert not [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.lower() in ROLES]


def test_only_places_that_audit_afterwards_read_without_the_protection():
    found = set()
    for path in DOCUMENT_FLOW:
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found |= {f"{path.name}:{function.name}" for n in ast.walk(function) if isinstance(n, ast.keyword) and n.arg == "protect"
                          and isinstance(n.value, ast.Constant) and n.value.value is False}
    assert found == UNPROTECTED


@pytest.mark.parametrize("source", [
    "if ctx.role == 'ADMIN': pass", "ok = role in ('EMPLOYEE', 'NEW_HIRE')", "ok = ctx.role.lower() == 'admin'", "from rag_shared.policy import ADMIN as BOSS\nok = ctx.role != BOSS",
    "TEAM = ('ADMIN', 'DEPT_MANAGER')\nok = ctx.role in TEAM", "ok = {'ADMIN': 'all'}[ctx.role]", "ok = {'ADMIN': 'all'}.get(ctx.role)", "ok = policy.ADMIN == ctx.role",
    "TEAM = frozenset({'ADMIN', 'DEPT_MANAGER'})\nok = ctx.role in TEAM", "TEAM: tuple[str, ...] = ('ADMIN',)\nok = ctx.role in TEAM",
    "TEAM: frozenset[str] = frozenset(('ADMIN',))\nok = ctx.role in TEAM", "TEAM = tuple(set(['EMPLOYEE']))\nok = ctx.role not in TEAM",
    "match ctx.role:\n    case 'ADMIN': pass"])
def test_the_search_catches_other_ways_to_write_it(source):
    assert role_checks(source)


def test_a_role_list_from_the_settings_is_not_a_role_name():
    assert not role_checks("ok = ctx.role in request_policy(request, 'admin_features').ontology.roles")
