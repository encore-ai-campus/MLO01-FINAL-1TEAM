"""보안 등급을 견주는 곳은 `rag_shared/policy` 뿐(회사별 규칙 조립 계획 3.4 · 9절). 흐름 코드는 `policy.protection` 의 함수에 묻는다.

글자를 찾지 않고 코드 구조를 읽는다. 이름은 모듈을 불러 **실제 값**을 보므로 `from … import GRADE_A as X` · `policy.GRADE_A` 로 피하지 못하고,
지역 변수 · 기본 인자 · 반복문에 담은 것도 따라간다. SQL 은 글(f-string · 이어 붙인 글 포함)에서 `security_level` 이나 등급 글자를 견주는 것을 찾는다.
값으로만 쓰는 것(감사 상세 · 돌려주는 값)과 `Literal`, 네 등급 모두와 견주어 아는 값인지만 보는 것은 등급을 가르지 않아 보지 않는다.
"""
import ast
import importlib
import re
from pathlib import Path

import pytest

APPS = Path(__file__).parents[2] / "apps"
GRADES = frozenset("ABCD")
PAIR = "등급과 허용 부서의 짝(C 는 전사, D 는 공개, A · B 는 부서 목록)은 자료의 모양이라 누구를 막는 판정이 아님"
# (파일, 견주는 식) → 등급을 견주어도 되는 이유. 새 줄을 더하기 전에 `policy.protection` 에 넣을 판정인지 먼저 봄
ALLOWED = {
    ("rag_shared/source_check.py", "lv not in WHOLE.values()"): PAIR,
    ("rag_shared/source_check.py", "grade in WHOLE.values()"): PAIR,
    ("rag_shared/source_check.py", "WHOLE.get(depts[0], 'B')"): "등급을 적지 않은 머리말의 등급을 허용 부서로 정함(5.4)",
    ("rag_shared/source_check.py", "WHOLE.get(depts[0]) == grade"): PAIR,
    ("rag_api/documents/admin/acl.py", "body.security_level in DEPT_LEVELS"): PAIR,
    ("rag_api/documents/admin/acl.py", "target_level in DEPT_LEVELS"): PAIR,
    ("rag_api/settings/ontology_admin.py", "frozenset(get_args(ConceptLevel)) - set(WHOLE_DEPTS)"): PAIR,
    ("rag_api/settings/ontology_admin.py", "level in WHOLE_DEPTS"): PAIR,
    ("rag_api/settings/ontology_admin.py", "WHOLE_DEPTS[level]"): PAIR,
    ("rag_api/settings/ontology_admin.py", "row['security_level'] in DEPT_SCOPED"): PAIR,
    ("rag_api/ontology_requests/service.py", "level not in WHOLE_DEPTS"): PAIR,
    ("rag_api/ontology_requests/service.py", "values['security_level'] in WHOLE_DEPTS"): PAIR,
    ("rag_api/ontology_requests/service.py", "security_level = ANY($?::tex"): "전사 · 공개 용어는 어느 부서나 변경을 요청함. 볼 수 있는지가 아니라 어느 용어가 자기 부서 몫인지",
    ("rag_api/feedback/review.py", "level in DEPT_LEVELS"): "거부 사유가 A급을 이미 뺀 뒤, 못 보는 B급의 소관 부서만 알려 줌(19차 2절 2)",
    ("rag_api/feedback/review.py", "security_level = ANY($?::tex"): "답변이 가려질 수 있는 신고만 고르는 거르기. 볼 수 있는지는 정하지 않고 검수 범위 안에서만 좁힘",
    ("rag_shared/term_overlap.py", "security_level = $2 AND al"): "두 용어의 열람 범위가 같은지. 어느 등급인지는 보지 않음",
    ("rag_pipeline/pack_ontology.py", "row['security_level'] <= source['security_level']"): "용어가 출처보다 넓은지. DB 트리거 fn_sync_doc_acl_to_semantics 와 같은 식",
    ("rag_api/main.py", "'D' in rule.grades"): "외부 전송은 회사 정책 값(전송 정책 파일)이라 핵심 보호가 아님. 질문의 선언 등급을 허용하는지 봄",
}

SQL_WORD = re.compile(r"\b(SELECT|WHERE|AND|OR|UPDATE|NOT|FROM|SET)\b")
COMPARED = r"(?:=|<>|!=|<=?|>=?|~|(?:NOT\s+)?IN\b|(?:NOT\s+)?LIKE\b|(?:NOT\s+)?BETWEEN\b|IS\s+(?:NOT\s+)?DISTINCT\b)"
# 열 뒤: 형 바꾸기, 그리고 함수 · 괄호 · 배열로 감싼 끝(coalesce(d.security_level, 'D') · (d.security_level, d.doc_id) · ARRAY[d.security_level])
WRAPPED = r"(?:::\w+)?(?:[^()\[\]]*[)\]](?:::\w+)?)?"
SQL_CHECK = re.compile(rf"security_level{WRAPPED}\s*(?:{COMPARED}|&&|<@|@>)|{COMPARED}\s*(?:\w*\s*[(\[]\s*)?[\w$?.]*security_level|{COMPARED}\s*\(?\s*(?:ARRAY\s*\[\s*)?'[ABCD]'|'[ABCD]'\s*{COMPARED}|CASE\s+\S*security_level", re.I)
SQL_ASSIGNED = re.compile(r"\bSET\b.*?(?=\bWHERE\b|\Z)", re.S | re.I)
# 인자나 부르는 쪽이 등급이면 견주는 것과 같은 메서드 · 함수
COMPARING_CALLS = {"startswith", "endswith", "index", "count", "find", "get", "issubset", "issuperset", "isdisjoint", "intersection", "difference", "symmetric_difference",
                   "eq", "ne", "contains", "fullmatch", "match", "search", "__eq__", "__ne__", "__contains__", "__getitem__"}
KEEPS_GRADES = {"set", "frozenset", "tuple", "list", "sorted", "iter", "dict", "str", "keys", "values", "items", "copy", "union", "lower", "upper"}


def _grade_value(value) -> bool:
    """등급 하나이거나 등급만 담은 묶음(사전은 열쇠가 등급)."""
    if isinstance(value, str):
        return value in GRADES
    if isinstance(value, dict):
        return _grade_value(set(value))
    return isinstance(value, (set, frozenset, tuple, list)) and any(v in GRADES for v in value if isinstance(v, str)) and all(v in GRADES for v in value if v)


def _call_name(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _is_level(node) -> bool:
    """`doc["security_level"]` · `doc.security_level`: 크기를 견주면 등급의 높낮이를 아는 것."""
    return (getattr(node, "attr", None) or getattr(getattr(node, "slice", None), "value", None)) == "security_level"


class _Scope:
    """이름이 등급인지: 이 함수 안에서 등급을 담은 이름, 아니면 모듈을 부른 실제 값."""
    def __init__(self, names: dict, node: ast.AST):
        self.names, self.local = names, set()
        size = -1
        while size != len(self.local):  # x = GRADE_A; y = x 처럼 이어지는 것까지
            size = len(self.local)
            for n in ast.walk(node):
                for target, value in self._bound(n):
                    if self.grade(value):
                        self.local |= {t.id for t in ast.walk(target) if isinstance(t, ast.Name)}

    @staticmethod
    def _bound(n):
        if isinstance(n, ast.Assign):
            yield from ((t, n.value) for t in n.targets)
        elif isinstance(n, (ast.AnnAssign, ast.NamedExpr)) and n.value is not None:
            yield n.target, n.value
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
            yield n.target, n.iter
        elif isinstance(n, ast.arguments):
            spots = [*n.posonlyargs, *n.args]
            yield from ((ast.Name(a.arg), d) for a, d in [*zip(spots[len(spots) - len(n.defaults):], n.defaults), *zip(n.kwonlyargs, n.kw_defaults)] if d is not None)

    def _value(self, node):
        """모듈 이름과 그 속성의 실제 값. 모르면 None."""
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        if isinstance(node, ast.Attribute) and (owner := self._value(node.value)) is not None:
            return getattr(owner, node.attr, None)
        return None

    def _looked_up(self, node) -> dict | None:
        """값이 등급일 수 있는 사전에서 꺼내는 식(`WHOLE.values()` · `WHOLE.get(x)` · `WHOLE[x]`)의 그 사전."""
        taken = node.func.value if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("values", "get", "items") else None
        table = self._value(node.value if isinstance(node, ast.Subscript) else taken) if taken is not None or isinstance(node, ast.Subscript) else None
        return table if isinstance(table, dict) and all(isinstance(v, str) for v in table.values()) else None

    def _any_grade(self, node) -> bool:
        """네 등급 모두를 담은 이름인지: `in` 으로 견주면 아는 값인지만 봄."""
        if isinstance(node, ast.Call) and _call_name(node) in ("set", "frozenset") and len(node.args) == 1:
            return self._any_grade(node.args[0])
        value = self._value(node)
        return isinstance(value, (set, frozenset, tuple, list)) and set(value) == GRADES

    def grade(self, node) -> bool:
        if isinstance(node, ast.Constant):
            return _grade_value(node.value)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            filled = [e for e in node.elts if not (isinstance(e, ast.Constant) and not e.value)]  # 빈 값을 섞은 묶음도 등급 묶음
            return bool(filled) and all(self.grade(e) for e in filled)
        if isinstance(node, ast.Dict):
            return bool(node.keys) and all(k is not None and self.grade(k) for k in node.keys)
        if isinstance(node, ast.Name) and node.id in self.local:
            return True
        if isinstance(node, (ast.Name, ast.Attribute)):
            return _grade_value(self._value(node))
        if isinstance(node, (ast.Call, ast.Subscript)) and (table := self._looked_up(node)) is not None:
            return _grade_value(set(table.values()))
        if isinstance(node, ast.Call):
            inside = [*node.args, *([node.func.value] if isinstance(node.func, ast.Attribute) else [])]
            return _call_name(node) in KEEPS_GRADES and any(map(self.grade, inside))
        if isinstance(node, (ast.SetComp, ast.ListComp, ast.GeneratorExp)):
            return self.grade(node.elt)
        parts = {ast.IfExp: ("body", "orelse"), ast.Starred: ("value",), ast.Subscript: ("value",), ast.BinOp: ("left", "right"), ast.NamedExpr: ("value",)}
        return any(self.grade(getattr(node, name)) for name in parts.get(type(node), ()))

    def compares(self, n) -> bool:
        if isinstance(n, ast.Compare):
            if all(isinstance(op, (ast.In, ast.NotIn, ast.LtE)) for op in n.ops) and self._any_grade(n.comparators[-1]):
                return self.grade(n.left)
            letters = n.comparators[-1]  # level in "AB"
            if isinstance(n.ops[-1], (ast.In, ast.NotIn)) and isinstance(letters, ast.Constant) and isinstance(letters.value, str) and letters.value:
                return set(letters.value) <= GRADES
            ordered = any(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in n.ops)
            return any(self.grade(side) or (ordered and _is_level(side)) for side in (n.left, *n.comparators))
        if isinstance(n, ast.BinOp):
            return isinstance(n.op, (ast.Sub, ast.BitAnd, ast.BitOr, ast.BitXor)) and (self.grade(n.left) or self.grade(n.right))
        if isinstance(n, ast.Subscript):
            return isinstance(n.ctx, ast.Load) and self.grade(n.value) and not isinstance(n.slice, (ast.Constant, ast.Slice))
        if isinstance(n, ast.MatchValue):
            return self.grade(n.value)
        if isinstance(n, ast.Call) and _call_name(n) in COMPARING_CALLS:
            if _call_name(n) == "issuperset" and self._any_grade(n.func.value):
                return False
            return any(map(self.grade, [*n.args, *([n.func.value] if isinstance(n.func, ast.Attribute) else [])]))
        return False


def _text(node) -> str | None:
    """글 하나로 이어 본 문자열 식. 채우는 자리는 `$?`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(p.value if isinstance(p, ast.Constant) else "$?" for p in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        return None if left is None and right is None else f"{left or '$?'}{right or '$?'}"
    return None


def _sql_checks(tree: ast.AST):
    docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}  # 설명 글
    seen = set(docs)
    for n in ast.walk(tree):  # 바깥 식부터: 이어 붙인 글은 통째로 한 번만
        if id(n) in seen or (text := _text(n)) is None:
            continue
        seen |= {id(part) for part in ast.walk(n)}
        text = SQL_ASSIGNED.sub("", text)
        if "security_level" in text.lower() or SQL_WORD.search(text):  # 열 이름이 있으면 WHERE · AND 없는 조각도
            yield from (" ".join(text[m.start():m.end() + 12].split()) for m in SQL_CHECK.finditer(text))


def _literals(tree: ast.AST) -> set[int]:
    return {id(x) for n in ast.walk(tree) if isinstance(n, ast.Subscript) and getattr(n.value, "id", "") == "Literal" for x in ast.walk(n)}


def grade_checks(tree: ast.Module, names: dict) -> set[str]:
    """`names` 는 그 모듈을 부른 이름표."""
    found, skipped = set(_sql_checks(tree)), _literals(tree)
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))]
    for scope_node in (tree, *functions):
        scope = _Scope(names, scope_node) if scope_node is not tree else _Scope(names, ast.Module([], []))
        found |= {ast.unparse(n.value if isinstance(n, ast.MatchValue) else n) for n in ast.walk(scope_node) if id(n) not in skipped and scope.compares(n)}
    return found


def _modules():
    for app in ("rag_api", "rag_pipeline", "rag_shared"):
        for path in sorted((APPS / app).rglob("*.py")):
            where = path.relative_to(APPS)
            if where.parts[:2] != ("rag_shared", "policy") and path.stem != "__main__":
                yield where, path


def _names(where: Path, tree: ast.Module) -> dict:
    """그 모듈의 이름표. 외부 패키지가 없는 환경(`mcp`)이면 우리 모듈에서 가져온 이름만."""
    try:
        return vars(importlib.import_module(".".join(where.with_suffix("").parts).removesuffix(".__init__")))
    except ModuleNotFoundError as e:
        assert not (e.name or "").startswith("rag_"), e
    ours = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("rag_")]
    return {a.asname or a.name: getattr(importlib.import_module(n.module), a.name, None) for n in ours for a in n.names}


def test_grades_are_compared_only_in_the_protection_policy():
    found = set()
    for where, path in _modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found |= {(where.as_posix(), check) for check in grade_checks(tree, _names(where, tree))}
    assert found - ALLOWED.keys() == set(), "막는 판정이면 policy.protection 의 함수로, 자료의 모양이면 이유와 함께 허용 목록에"
    assert ALLOWED.keys() - found == set(), "사라진 줄은 허용 목록에서 뺌"


SETUP = "import operator\nfrom rag_shared import policy\nfrom rag_shared.policy import GRADE_A\nfrom rag_shared.policy import GRADE_A as X\nfrom rag_shared.source_check import WHOLE, SECURITY_LEVELS\n"


@pytest.mark.parametrize("source", [
    'def f(doc): return doc["level"] == "A"',
    "def f(level): return level != X",
    "def f(level): return policy.GRADE_A == level",
    "def f(level): return policy.protection.GRADE_A == level",
    "def f(level):\n    top = GRADE_A\n    also = top\n    return level is also",
    "def f(level, worst=GRADE_A): return level == worst",
    'def f(level): return level in ("B", "C", "D")',
    "def f(level): return level not in {GRADE_A}",
    "def f(level): return level in SECURITY_LEVELS[1:]",
    "def f(level): return any(level == g for g in SECURITY_LEVELS)",
    "def f(levels): return set(levels) - {GRADE_A}",
    "def f(level): return {GRADE_A: 404}[level]",
    "def f(level): return level in WHOLE.values()",
    "def f(level, dept): return WHOLE[dept] == level",
    'def f(old, new): return old["security_level"] < new["security_level"]',
    "def f(level): return operator.eq(level, GRADE_A)",
    "def f(level): return level.startswith(X)",
    'def f(level):\n    match level:\n        case "A":\n            return 1',
    "def f(level): return (lambda g: g == X)(level)",
    'Q = "SELECT 1 FROM document d WHERE d.security_level <> \'A\'"',
    'Q = "SELECT 1 FROM document d WHERE d.security_level = $1"',
    'Q = "SELECT 1 FROM document d WHERE d." + "security_level" + " <> " + "$1"',
    "Q = f\"SELECT 1 FROM document d WHERE d.security_level IN ('{GRADE_A}')\"",
    'def f(d): return f" AND {d}.security_level <> \'A\'"',
    "Q = \"SELECT 1 FROM document d WHERE 'A' = d.security_level\"",
    "def f(d): return Sql(f\"{d}.security_level <> 'A'\")",
    "def f(d): return Sql(f\"$? = {d}.security_level\")",
    "Q = \"select 1 from document d where d.security_level <> 'A'\"",
    "Q = 'SELECT 1 FROM document d WHERE $1 = d.security_level'",
    "Q = \"SELECT 1 FROM document d WHERE d.security_level BETWEEN 'B' AND 'D'\"",
    "Q = 'SELECT 1 FROM document d WHERE d.security_level::text = $1'",
    "Q = 'SELECT 1 FROM document d WHERE (d.security_level)::text = $1'",
    "Q = \"SELECT 1 FROM document d WHERE coalesce(d.security_level, 'D') = $1\"",
    "Q = \"SELECT 1 FROM document d WHERE $1 = coalesce(d.security_level, 'D')\"",
    "Q = 'SELECT 1 FROM document d WHERE (d.security_level, d.doc_id) = ($1, $2)'",
    "Q = \"SELECT 1 FROM document d WHERE ARRAY[d.security_level] && ARRAY['A', 'B']\"",
    'def f(level): return level in "AB"',
    'def f(level): return level not in "A"',
    'def f(level): return level in ("A", "")',
    'def f(level): return level in {None, "A"}',
])
def test_the_check_is_not_avoided_by(source):
    names: dict = {}
    exec(SETUP, names)  # noqa: S102 — 위의 고정 글
    assert grade_checks(ast.parse(SETUP + source), names)


@pytest.mark.parametrize("source", [
    'def f(doc): return {"security_level": GRADE_A, "level": doc["security_level"]}',
    'def f(old, new): return old["security_level"] != new["security_level"]',
    'L = Literal["A", "B"]',
    "def f(level): return level in SECURITY_LEVELS",
    "def f(dept): return dept in WHOLE",
    'Q = "UPDATE document SET security_level = $2 WHERE doc_id = $1"',
    'Q = "SELECT d.security_level FROM document d WHERE d.doc_id = $1"',
    'Q = "update document set security_level = $2 where doc_id = $1"',
    'Q = "INSERT INTO document (doc_id, security_level, allowed_depts) VALUES ($1, $2, $3)"',
    'def f(code): return code in ("", None) or code in "XY"',
    'def f(x):\n    """security_level = \'A\' AND 는 설명"""\n    return x == "E"',
])
def test_the_check_leaves_values_alone(source):
    names: dict = {}
    exec(SETUP, names)  # noqa: S102 — 위의 고정 글
    assert grade_checks(ast.parse(SETUP + source), names) == set()
