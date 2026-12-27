"""이 사람이 이 문서를 볼 수 있는지는 `rag_shared/policy/document_view.py` 한 곳만 정한다. 다른 파일은 `can_view` · `view_sql` 에 묻는다.

글자가 아니라 코드 구조를 읽는다. 다음을 찾고, 볼 수 있는지를 정하는 것이 아니면 까닭을 적는다.
- 요청자의 겸직 부서(`.extra_depts`)를 읽음: 자기 부서를 모두 모으는 자리는 여기뿐이어야 함.
- 한시로 열린 부서(`.granted_depts` · `.reads` · `.lent`)를 읽음: 읽기에만 듣는 것이라 관리 · 검수 · 올리기가 쓰면 그 부서의 관리가 열림.
- 요청자의 부서나 문서의 열람 부서(담은 이름 포함)를 견주거나 집합으로 겹침.
- 볼 수 있는 범위를 요청의 규칙(`request_reader`) 밖에서 만들거나 넓힘: `document_view` 의 `viewer` · `reader` · `Viewer` · `EVERY_DEPT` · `Group` 을 가져옴(모듈째, 그리고 다른 `rag_` 모듈이
  다시 내보낸 것도 이름만 보고),
  `Viewer(…)` · `Reader(…)` 를 손으로 만듦, `any_dept` · `any_type` · `among` · `every_dept` · `groups` · `grade_a` 를 읽거나 바꿔 넣음.
- SQL 글에서 문서의 종류를 목록과 견줌(`doc_type = ANY` · `IN`). 규칙이 부서와 종류를 함께 보므로 종류만 따로 보면 틀림.
- SQL 글에서 `allowed_depts` 를 겹침 · 포함 · `ANY` · `ALL` 로 견주거나(형 바꿈 · 괄호 포함) `unnest` · `array_position` 으로 품.
함수 안의 식뿐 아니라 파일과 클래스에 바로 적은 식도 봄.
못 잡는 모양: 다른 함수에 부서를 인자로 넘겨 거기서 견주는 것, 글을 이어 붙여 만든 열 이름, SQL 에서 `AS` 로 바꾼 이름과 `array_length` · `cardinality` 같은
다른 배열 함수, 이름을 글로 적어 가져오는 것(`importlib`), 파이썬의 `.count` · `.index` · `getattr` · `match`, 함수 밖에서 담은 이름을 함수 안에서 견주는 것,
다른 모듈을 통째로 가져와 거기 있는 이름을 부르는 것(`acl.Viewer(…)`), `replace(who, view=…)` 로 남의 범위를 싣는 것, 문서나 요청자의 값을 꾸며서 `can_view` · `request_reader` 에
묻는 것, 종류를 `=` 로 하나만 견주는 SQL, 이름을 바꿔 다시 내보낸 것, `pack_*` 모듈을 거쳐 가져온 것.
"""
import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

APPS = Path(__file__).parents[2] / "apps"
ONLY = "rag_shared/policy/document_view.py"
SHAPE = "요청자나 입력의 모양을 확인함. 문서를 보지 않음"
ORDER = "볼 수 있는 것으로 거른 뒤 보여 주는 차례와 기준 부서를 고름"
SAME = "두 열람 값이 같은지. 요청자를 보지 않음"
GUARD = "DB 의 제약이 이 글 그대로인지. 문서를 보지 않음"
REAL = "부서 표에 있는 코드인지. 요청자를 보지 않음"
RULES = "두 규정이 같은 사람에게 적용되는지, 어느 쪽이 부서 세칙인지. 요청자를 보지 않음"
TYPE = "넘겨받은 범위의 형 표기. 만들지 않음"
READS = "읽기의 자리: 한시로 열린 부서까지(23차 121줄). 관리 · 검수 · 올리기는 `who.view`"
SCREEN = "사전 화면에서 관리 목록을 지나가는 사람(시스템 관리자)과 자기가 낸 변경 요청 목록: 출처 문서의 A급만 가림(22차 82줄). 그 밖의 사람은 `who.view` 그대로"
ALLOWED = {
    ("rag_shared/auth_context.py", ".granted_depts"): "인증 제공자가 채워 보내면 막음. 문서를 보지 않음",
    ("rag_api/knowledge_engine/engine.py", ".granted_depts"): "답을 만드는 사이에 닫혔는지 견줄 값을 넘김",
    ("rag_api/knowledge_engine/acl.py", ".granted_depts"): "답을 만드는 사이에 닫혔는지. 문서와 견주지 않음",
    **dict.fromkeys((("rag_api/" + name, ".reads") for name in ("knowledge_engine/acl.py", "documents/service.py", "search/archive.py", "feedback/service.py", "feedback/review.py")), READS),
    ("rag_pipeline/ingestion.py", ".reads"): "올린 사람이 읽을 수 있는 상대와 부딪칠 때만 검수로 돌리려고 작업 행에 적어 둠. 올릴 수 있는지는 정하지 않음",
    ("rag_api/accounts/dept_access.py", "body.dept_code in (locked.row['dept_code'], *locked.row['extra_depts'])"): "바꿀 사람에게 이미 열려 있는 부서인지. 문서를 보지 않음",
    ("rag_api/accounts/dept_access.py", "locked.row['dept_code'] in new"): "더하려는 겸직이 주 부서인지. 문서를 보지 않음",
    ("rag_api/accounts/dept_access.py", "code not in before"): "이미 있는 겸직인지. 문서를 보지 않음",
    ("rag_api/accounts/dept_access.py", "code not in body.remove"): "뺄 겸직인지. 문서를 보지 않음",
    ("rag_api/accounts/dept_access.py", "after == before"): "겸직이 바뀌는지. 문서를 보지 않음",
    ("rag_api/knowledge_engine/conflict_priority.py", "base.isdisjoint({rule.dept_owner, *(rule.allowed_depts if rule.closed else ())})"): RULES,
    ("rag_api/knowledge_engine/conflict_priority.py", "self.dept_owner not in self.allowed_depts"): RULES,
    ("rag_shared/policy/protection.py", "set(a['allowed_depts']).isdisjoint(b['allowed_depts'])"): RULES,
    ("rag_api/settings/ontology_candidates.py", ".every_dept"): "모든 부서를 보는 사람에게는 LLM 후보를 뽑은 때의 값을 묻지 않음. 문서를 볼 수 있는지는 `view_sql` 이 따로 봄",
    ("rag_api/auth/account_operations.py", "'\\x00' in data.dept_code"): SHAPE,
    ("rag_shared/source_header.py", 'k not in form'): SHAPE,
    ("rag_shared/source_header.py", "line.partition(':')[0].strip() not in given"): SHAPE,
    ("rag_shared/source_header.py", "k == 'effective_to'"): SHAPE,
    ("rag_shared/source_header.py", "set(given) - {'effective_to', 'doc_id'}"): SHAPE,
    ("rag_shared/source_header.py", "head.get('allowed_depts') != ''"): SHAPE,
    ("rag_api/settings/ojt.py", "ctx.extra_depts"): SHAPE,
    ("rag_api/settings/ojt.py", "ctx.dept_code == ctx.dept_code.strip()"): SHAPE,
    ("rag_shared/auth_context.py", "ctx.extra_depts"): SHAPE,
    ("rag_pipeline/auth.py", "account.extra_depts"): "로그인한 계정을 요청자의 모양으로 옮김",
    ("rag_api/knowledge_engine/acl.py", "before.extra_depts"): "요청자의 계정이 요청 처음과 같은지. 문서와 견주지 않음",
    ("rag_api/qa/service.py", "ctx.extra_depts"): ORDER,
    ("rag_api/search/service.py", "ctx.extra_depts"): ORDER,
    ("rag_api/search/service.py", "{ctx.dept_code, *ctx.extra_depts} - {None, COMMON_DEPT}"): ORDER,
    ("rag_api/search/service.py", "t.dept_owner not in mine"): ORDER,
    ("rag_api/qa/service.py", "d not in visible"): "모두 볼 수 있다고 이미 판정한 문서 번호와 견줌",
    ("rag_api/ontology_requests/service.py", "$? = ANY(c.allowed_depts)"): "어느 용어의 변경을 요청할 수 있는지(자기 부서 몫). 출처를 볼 수 있는지는 `view_sql` 이 따로 봄",
    ("rag_shared/policy/who.py", "allowed == ANY"): "권한 규칙의 누가: 사람의 주 부서와 규칙을 견줌",
    ("rag_shared/policy/who.py", "value in allowed"): "권한 규칙의 누가: 사람의 주 부서와 규칙을 견줌",
    ("rag_api/documents/admin/acl.py", "set(new_depts) != set(old_depts)"): SAME,
    ("rag_pipeline/ingestion.py", "set(meta['allowed_depts']) != set(existing.allowed_depts)"): SAME,
    ("rag_pipeline/restore_request.py", "(doc['current_version_id'], doc['security_level'], sorted(doc['allowed_depts']), doc['is_discoverable'], current['effective_to'] if current else None)"
     " != (self.current_id, self.security_level, sorted(self.allowed_depts), self.is_discoverable, self.current_end)"): SAME,
    ("rag_pipeline/batch_import.py", "(document['dept_owner'], document['allowed_depts'], document['security_level']) == (dept, depts, security_level({'allowed_depts': depts}))"): SAME,
    ("rag_shared/term_overlap.py", "allowed_depts <@ $3::"): SAME,
    ("rag_shared/term_overlap.py", "allowed_depts @> $3::"): SAME,
    ("rag_api/settings/ontology_admin.py", "d not in active"): REAL,
    ("rag_pipeline/pack_knowledge.py", "used - known"): REAL,
    ("rag_pipeline/pack_knowledge.py", "{code for row in owned for code in (row['dept_owner'], *row['allowed_depts'])} - WHOLE.keys()"): REAL,
    ("rag_pipeline/pack_knowledge_input.py", "{code for row in (*(doc.meta for doc in docs), *concepts) for code in (row['dept_owner'], *row['allowed_depts'])} - WHOLE.keys()"): REAL,
    ("rag_shared/source_check.py", "d not in departments"): REAL,
    ("rag_shared/db_contract_v24.py", "array_position(accepted_allowed_depts"): GUARD,
    ("rag_shared/policy_settings/__init__.py", "import reader"): "요청에 고정한 설정으로 범위를 만드는 `request_reader`. 여기뿐이어야 함",
    ("rag_shared/policy_settings/roles.py", ".grade_a"): "저장할 역할의 A급 칸이 받을 수 있는 값인지, 다른 부서나 겸직 부서의 A급이 열리는 역할인지. 사람의 범위는 만들지 않음",
    ("rag_shared/concept_access.py", "import Viewer"): TYPE,
    ("rag_api/knowledge_engine/acl.py", "import Viewer"): TYPE,
    ("rag_api/feedback/review.py", "import Viewer"): TYPE,
    ("rag_pipeline/builder_upload.py", "import Viewer"): TYPE,
    ("rag_api/search/archive.py", "import Viewer"): TYPE,
    ("rag_api/documents/admin/access.py", "import Viewer"): TYPE,
    ("rag_shared/concept_access.py", ".any_type"): "출처 문서가 없는 용어: 종류가 없어 부서와 A급만 봄",
    ("rag_api/settings/ontology_admin.py", "import Viewer"): TYPE,
    ("rag_api/knowledge/tasks.py", "import Viewer"): TYPE,
    ("rag_pipeline/intake_store.py", "import Viewer"): TYPE,
    ("rag_pipeline/worker.py", "import Viewer"): TYPE,
    ("rag_pipeline/conflict_check.py", "import Viewer"): TYPE,
    ("rag_api/knowledge/candidate_lines.py", "import Viewer"): TYPE,
    ("rag_api/documents/admin/acl.py", "dept not in (*doc['allowed_depts'], *WHOLE)"): "새로 더하는 부서인지(켜져 있는지 물을 것). 요청자를 보지 않음",
    ("rag_api/knowledge/answers.py", "{dept, *WHOLE}.intersection(depts)"): "추천한 부서가 이미 그 문서를 보는지. 요청자를 보지 않음",
    ("rag_api/knowledge/recommend.py", "allowed_depts && $?::"): "추천할 부서가 이미 그 문서를 보는지. 요청자를 보지 않고, 무엇을 추천했는지는 알리지 않음",
    ("rag_api/knowledge/departments.py", "body.dept_code in WHOLE"): "부서 코드로 쓸 수 없는 이름인지",
    ("rag_pipeline/jobs/knowledge.py", "{payload['dept'], *WHOLE}.isdisjoint(named[0]['allowed_depts'])"): "추천한 부서가 그새 그 문서를 보게 됐는지. 요청자가 없는 밤 작업",
    ("rag_api/settings/ontology_admin.py", ".any_dept"): SCREEN,
    ("rag_api/ontology_requests/service.py", ".any_dept"): SCREEN,
    ("rag_api/knowledge_engine/acl.py", ".among"): "참고 사례를 빼고 찾을 때 SQL 을 짧게 함. 뺀 종류는 옆의 조건이 막아 넓어지지 않음",
    ("rag_api/knowledge_engine/acl.py", "doc_type = ANY"): "찾기의 종류 필터. 보기 조건 위에 좁히기만 함",
    ("rag_shared/policy/permission_sql.py", "doc_type = ANY"): "권한 규칙의 종류. 볼 수 있는지는 `view_sql` 이 따로 봄",
    ("rag_shared/source_check.py", "d in WHOLE"): "등급과 열람 부서의 짝",
    ("rag_shared/source_check.py", "d not in WHOLE"): "등급과 열람 부서의 짝",
}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
OWN, READERS = {"dept_code", "extra_depts"}, {"allowed_depts"}
SETS = {"isdisjoint", "intersection", "issubset", "issuperset", "union", "difference"}
CAST = r"(?:\s*::\s*\w+(?:\[\])?)?"
SQL = re.compile(rf"allowed_depts{CAST}\s*\)*{CAST}\s*(?:&&|@>|<@)[^A-Z]{{0,20}}|(?:&&|@>|<@)\s*\(*\s*[\w.$]*allowed_depts"
                 rf"|\S+\s*(?:=|<>|!=)\s*(?:ANY|ALL|SOME)\s*\(+\s*[\w.$]*allowed_depts{CAST}\s*\)|(?:unnest|array_positions?)\s*\(+\s*[\w.$]*allowed_depts", re.I)

KINDS = re.compile(rf"doc_type{CAST}\s*\)*{CAST}\s*(?:(?:=|<>|!=)\s*(?:ANY|ALL|SOME)|(?:NOT\s+)?IN)\b", re.I)
MODULE, MAKES, RANGE = "document_view", {"viewer", "reader", "Viewer", "EVERY_DEPT", "Group", "*"}, {"any_dept", "any_type", "among", "every_dept", "groups", "grade_a", "granted_depts", "reads", "lent"}


def _may_hand_on(n: ast.ImportFrom) -> bool:
    """`document_view` 의 이름을 줄 수 있는 모듈인지: 우리 앱의 모듈은 어느 것이나(가져온 이름을 다시 내보낼 수 있음). 팩 설치(`pack_*`)의 `Reader` 는 파일을 읽는 다른 것."""
    module = n.module or ""
    return bool(n.level or module.startswith("rag_")) and not module.split(".")[-1].startswith("pack_")


def _ranges(tree: ast.AST) -> set[str]:
    """볼 수 있는 범위를 만들거나 넓히거나 들여다보는 자리."""
    found, called = set(), {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    own = set()  # 이 파일에서 Viewer · Reader 를 부르는 이름
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and _may_hand_on(n):
            found |= {f"import {a.name}" for a in n.names if a.name in MAKES}
            own |= {a.asname or a.name for a in n.names if a.name in ("Viewer", "Reader")}
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            found |= {f"import {MODULE}" for a in n.names if a.name.split(".")[-1] == MODULE}
        elif isinstance(n, ast.Attribute) and (n.attr == MODULE or n.attr in RANGE and not (n.attr == "groups" and id(n) in called)):  # `match.groups()` 는 정규식
            found.add(f".{n.attr}")
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            found |= {f"{n.func.id}(…)"} if isinstance(n.func, ast.Name) and n.func.id in own else set()
            found |= {f"{k.arg}=" for k in n.keywords if k.arg in ("groups", "grade_a")}
    return found


def _taken(node: ast.AST) -> str | None:
    """`ctx.dept_code` · `doc["allowed_depts"]` · `meta.get("allowed_depts")` 가 꺼내는 이름."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return node.slice.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args and isinstance(node.args[0], ast.Constant):
        return node.args[0].value
    return None


def _mentions(node: ast.AST, names: set[str]) -> bool:
    return any(_taken(n) in OWN | READERS or (isinstance(n, ast.Name) and n.id in names) for n in ast.walk(node))


def _held(nodes: list[ast.AST]) -> set[str]:
    """이 마디들에서 부서를 담은 이름."""
    names, size = set(), -1
    while size != len(names):
        size = len(names)
        for n in nodes:
            pairs = [(t, n.value) for t in n.targets] if isinstance(n, ast.Assign) else [(n.target, n.value)] if isinstance(n, (ast.AnnAssign, ast.NamedExpr)) and n.value else \
                [(n.target, n.iter)] if isinstance(n, (ast.For, ast.comprehension)) else []
            names |= {t.id for target, value in pairs if _holds(value, names) for t in ast.walk(target) if isinstance(t, ast.Name)}
    return names


def _holds(value: ast.AST, names: set[str]) -> bool:
    """값이 부서(들) 그 자체인지: 꺼낸 것, 묶은 것, 고른 것. 부서로 셈한 다른 값은 아님."""
    if _taken(value) in OWN | READERS or (isinstance(value, ast.Name) and value.id in names):
        return True
    if isinstance(value, ast.Call):
        return isinstance(value.func, ast.Name) and value.func.id in ("set", "frozenset", "list", "tuple", "sorted") and any(_holds(a, names) for a in value.args)
    if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
        return any(_holds(e, names) for e in value.elts)
    if isinstance(value, (ast.SetComp, ast.ListComp, ast.GeneratorExp)):
        return any(_holds(g.iter, names) for g in value.generators)
    parts = {ast.IfExp: ("body", "orelse"), ast.Starred: ("value",), ast.BinOp: ("left", "right"), ast.BoolOp: ("values",)}
    found = [getattr(value, name) for name in parts.get(type(value), ())]
    return any(_holds(v, names) for part in found for v in (part if isinstance(part, list) else [part]))


def _outside_functions(tree: ast.AST) -> Iterator[ast.AST]:
    """함수 밖의 마디. 클래스에 바로 적은 것도 듦."""
    for child in ast.iter_child_nodes(tree):
        if not isinstance(child, FUNCTIONS):
            yield child
            yield from _outside_functions(child)


def _compares(n: ast.AST, names: set[str]) -> bool:
    if isinstance(n, ast.Compare):
        return not all(isinstance(op, (ast.Is, ast.IsNot)) for op in n.ops) and any(_holds(side, names) for side in (n.left, *n.comparators))
    if isinstance(n, ast.BinOp):
        return isinstance(n.op, (ast.BitAnd, ast.BitOr, ast.Sub, ast.BitXor)) and (_holds(n.left, names) or _holds(n.right, names))
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in SETS:
        return any(_holds(side, names) for side in (n.func.value, *n.args))
    return isinstance(n, ast.Attribute) and n.attr == "extra_depts"


def view_checks(source: str) -> set[str]:
    tree = ast.parse(source)
    docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    texts = ["".join(p.value if isinstance(p, ast.Constant) else "$" for p in n.values) if isinstance(n, ast.JoinedStr) else n.value
             for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) or (isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs)]
    found = {" ".join(m.group().split()) for text in texts for pattern in (SQL, KINDS) for m in pattern.finditer(text)} | _ranges(tree)
    for nodes in ([*_outside_functions(tree)], *([*ast.walk(n)] for n in ast.walk(tree) if isinstance(n, FUNCTIONS))):
        names = _held(nodes)
        found |= {ast.unparse(n) for n in nodes if _compares(n, names)}
    return found


def test_only_one_file_decides_who_may_view_a_document():
    found = {(str(path.relative_to(APPS)), check) for path in sorted(APPS.rglob("*.py")) if path.relative_to(APPS).parts[0] != "ui"
             for check in view_checks(path.read_text(encoding="utf-8")) if str(path.relative_to(APPS)) != ONLY}
    assert not found - set(ALLOWED), "부서를 견주는 식이 늘었음: document_view 에 물을 일인지 먼저 봄"
    assert not set(ALLOWED) - found, "없어진 식은 허용 목록에서도 지움"


@pytest.mark.parametrize("body", [
    "return bool({ctx.dept_code, *ctx.extra_depts} & set(doc['allowed_depts']))", "return ctx.dept_code in doc.allowed_depts",
    "mine = ctx.dept_code\n    depts = doc['allowed_depts']\n    return any(d == mine for d in depts)", "return not {ctx.dept_code}.isdisjoint(meta.get('allowed_depts'))",
    "own = [ctx.dept_code, *ctx.extra_depts]\n    return own", "return Sql(f' AND {d}.allowed_depts && $?::text[]', (depts,))",
    "return 'SELECT 1 FROM document d WHERE $1 = ANY(d.allowed_depts)'", "return 'SELECT 1 FROM document WHERE $1::text[] && allowed_depts'",
    "return 'WHERE d.allowed_depts::text[] && $1'", "return 'WHERE (d.allowed_depts) && $1'", "return 'WHERE (d.allowed_depts)::text[] @> $1'", "return 'WHERE $1 && (d.allowed_depts)'",
    "return 'WHERE $1 <> ALL(d.allowed_depts)'", "return 'WHERE $1 = ANY (d.allowed_depts::text[])'", "return 'WHERE $1 IN (SELECT unnest(d.allowed_depts))'",
    "return 'WHERE array_position(d.allowed_depts, $1) IS NOT NULL'", "return Sql(f'array_position({d}.allowed_depts, $?)', (depts,))",
])
def test_the_search_catches_other_ways_to_write_it(body):
    assert view_checks(f"def f(ctx, doc, meta, d, depts):\n    {body}\n")


@pytest.mark.parametrize("source", [
    "SEEN = CTX.dept_code in DOC['allowed_depts']", "MINE = {CTX.dept_code}\nSEEN = MINE & set(DOC['allowed_depts'])", "class Rule:\n    seen = CTX.dept_code in DOC.allowed_depts",
    "if CTX.dept_code == DOC['allowed_depts'][0]:\n    SEEN = True",
])
def test_the_search_reads_what_is_written_outside_functions(source):
    assert view_checks(source)


@pytest.mark.parametrize("body", ["return can_view(viewer(ctx), doc)", "return 'allowed_depts' in form", "return body.allowed_depts is None",
                                  "return {'dept_code': ctx.dept_code}", "return 'SELECT d.allowed_depts, d.title FROM document d WHERE d.doc_id = ANY($1)'",
                                  "return 'UPDATE document SET allowed_depts = $1::text[] WHERE doc_id = $2'"])
def test_asking_or_passing_the_values_on_is_not_a_check(body):
    assert not view_checks(f"def f(ctx, doc, form, body):\n    {body}\n")


@pytest.mark.parametrize("source", [
    "from rag_shared.policy import document_view as dv\ndef f(ctx):\n    return dv.reader(ctx, DEFAULTS['document_view_permissions'])", "import rag_shared.policy.document_view\n",
    "from rag_shared import policy\ndef f(ctx, rules):\n    return policy.document_view.reader(ctx, rules)", "from rag_shared.policy.document_view import reader as made",
    "from rag_shared.policy_settings import DEFAULTS, reader\ndef f(ctx):\n    return reader(ctx, DEFAULTS['document_view_permissions'])", "from rag_api.knowledge_engine.acl import Viewer",
    "from rag_shared.policy.permission import Reader\ndef f(ctx, view):\n    return Reader(ctx, view)", "from .acl import Viewer as Range\ndef f(g):\n    return Range((g,), ())",
    "from rag_shared.policy.document_view import *", "from .document_view import viewer", "from rag_shared.policy.document_view import EVERY_DEPT",
    "def f(who):\n    return view_sql(who.view.any_dept())", "def f(who, doc):\n    return can_view(who.view.any_type(), doc)", "widen = Viewer.any_dept",
    "def f(who, doc):\n    return any(doc['doc_type'] in (g.doc_types or ()) for g in who.view.groups)", "def f(who, depts):\n    return replace(who.view, grade_a=depts)",
    "def f(who, doc):\n    return can_view(who.reads, doc)", "def f(v):\n    return v.lent", "def f(ctx):\n    return list(ctx.granted_depts)",
    "def f():\n    return 'SELECT 1 FROM document d WHERE d.doc_type = ANY($1)'", "def f():\n    return 'WHERE (d.doc_type)::text <> ALL($1)'", "def f():\n    return 'WHERE d.doc_type NOT IN ($1)'",
])
def test_a_range_made_or_widened_outside_the_request_is_caught(source):
    """다른 파일이 기본 규칙이나 옛 규칙으로 범위를 만들거나 넓히면 회사가 닫은 문서가 열림."""
    assert view_checks(source)


def test_a_file_that_may_name_the_type_may_not_build_it():
    """형 표기로 `Viewer` · `Reader` 를 가져온 파일도 손으로 만들면 따로 걸림(허용 목록에 없음). 이름이 같은 다른 것은 아님."""
    head = "from rag_shared.policy.document_view import Reader, Viewer\n"
    assert view_checks(head + "def f(v: Viewer) -> Reader: ...") == {"import Viewer"}
    assert view_checks(head + "def f(ctx, g):\n    return Reader(ctx, Viewer((g,), ()))") == {"import Viewer", "Viewer(…)", "Reader(…)"}
    assert not [check for _, check in ALLOWED if check.endswith("(…)")]
    assert not view_checks("from rag_pipeline.pack_files import Reader\ndef f(path):\n    return Reader(path)") and not view_checks("from csv import reader\ndef f(lines):\n    return reader(lines)")
    assert not view_checks("from rag_api.audit import view\ndef f(m, reader):\n    return view.Viewer(m.groups()), reader.find()")
