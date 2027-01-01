"""보안 정적 검사(계획 4.3)."""
import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

APP = Path(__file__).parents[2] / "apps" / "rag_api"
SHARED = APP.parent / "rag_shared"  # 서버가 쓰는 공용 함수(현행 판 조건 등)도 같은 검사를 받음
PIPELINE = APP.parent / "rag_pipeline"
KE = APP / "knowledge_engine"
SEARCH = APP / "search"  # 검색도 생성 LLM 0건(search.md, 검색 API 계획 3.4)
DOCUMENTS = APP / "documents"  # 원문 보기도 생성 LLM 0건(원문보기 구현계획 6절)
READS_DOCS = re.compile(r"\b(FROM|JOIN)\s+(chunk|document)\b", re.I)  # v2.1 단수형. document_version 은 따로
# 생성 LLM 클라이언트로 쓰일 수 있는 라이브러리·모듈
LLM_MODULES = re.compile(r"^(openai|anthropic|vllm|ollama|litellm|langchain\w*|google\.generativeai)(\.|$)|(^|\.)(llm\w*|qa)(\.|$)")


def trees(*roots):
    for f in sorted(f for root in roots or (APP, SHARED) for f in root.rglob("*.py")):
        name = f.relative_to(APP) if f.is_relative_to(APP) else f.relative_to(APP.parent)  # 공용은 rag_shared/...
        yield str(name), ast.parse(f.read_text(encoding="utf-8"))


# `{where}`(acl.py 의 열람 조각) 대신 다른 조각을 쓰거나 조각이 없는 SQL. 이름 → 있어야 할 자리(None 은 없음)
EXEMPT = {
    # 존재 공개 안내: 볼 수 "없는" 문서를 찾으므로 acl.py 의 hidden_predicate 를 `{hidden}` 에 넣음.
    # 공개 표시 문서의 ID·제목·소관 부서명만 읽고 본문·청크는 읽지 않음(설계 §3, K3)
    "DISCOVERABLE_SQL": "{hidden}",
    # 검색 통계: 팩·열람과 관계없이 현행 청크 전체의 토큰 빈도(BM25 통계와 같음).
    # 응답에 내지 않고 근거 부족 판정(IDF 덮음)에만 씀(계획 3.7)
    "TERM_STATS_SQL": None,
    # 원문 보기의 거부 판정: 있는데 볼 수 없는 문서(acl.py 의 denied_predicate)를 `{denied}` 에 넣어 존재 공개 여부·소관 부서만 읽음.
    # 본문·청크는 읽지 않음(감사·403/404 를 가르는 데만, 설계 §2.3)
    "DENIED_SQL": "{denied}",
    # 신고 검수: 부서 관리자 목록의 소관 판정(`dept_owner`)만. 응답에 내지 않음
    "LINEAGE_SQL": None,
    # 신고 검수: 답변이 가려질 수 있는 신고만 고르는 거르기. 문서의 등급과 현행 번호로 좁히기만 하고 응답에 내지 않음
    "RESTRICTED_SQL": None,
    # 신고 검수: 인용한 판마다 볼 수 있는지를 열(`{visible}`)로 읽어 `judge` 가 가름. 판의 머리말은 판정에만 쓰고 응답에 본문 없음
    "CITATIONS_SQL": ("{visible}", "{current}"),
    # ADMIN 전용 팩 목록: 팩 이름만 읽음
    "AVAILABLE_PACKS_SQL": None,
    # 답변 기록의 자료 판: 문서가 마지막으로 바뀐 시각 하나만 읽음. 응답에 내지 않음
    "DATA_VERSION_SQL": None,
    # 용어 사전 관리: 문서는 ID · 등급 · 허용 부서 · 종류만 읽어 볼 수 없는 문서(`{visible}` 의 반대)를 숨기거나 관련 문서 입력을 거름(22차 회신)
    "ADMIN_CONCEPTS_SQL": "{visible}",
    "RELATED_DOCS_SQL": "{visible}",
    # 용어 사전 쓰기 · 후보 승인의 잠금 순서(출처 문서 행 → 개념 행, 문서 등급 변경과 같은 순서): 출처 문서 행을 잠그기만 하고 값은 읽지 않음
    "SOURCE_LOCK_SQL": None,
    # 메모리에 올리는 용어 사전: 출처 문서의 종류만 읽음. 누가 그 용어를 보는지는 요청마다 `concept_access` 가 거름
    "FINGERPRINT_SQL": None,
    "CONCEPTS_SQL": None,
    # 사전 후보 검수(용어 사전과 같은 권한). `SOURCE_SEEN_SQL` 은 출처 문서가 있는지만 묻고 `CANDIDATES_SQL` 의 `{visible}` 과 늘 함께 걸림: 출처 문서는 ID · 등급 · 허용 부서 · 종류만 읽어 볼 수 없는 출처의 후보를 숨기거나(계획 2.1),
    # 승인 때 출처의 지금 등급 · 부서를 읽되 A급({derivable} 이 뺌) · 현행 판 없음은 행이 없게 함
    "CANDIDATES_SQL": "{visible}",
    "SOURCE_SEEN_SQL": None,
    "SOURCE_DOC_SQL": "{derivable}",
    # 관계 · 충돌 쌍: 잠그기만 하는 것과, 두 문서를 모두 볼 수 있는지 먼저 본 뒤 등급 · 부서를 줄에 옮기는 것
    "DOCUMENT_LOCK_SQL": None,
    "PAIR_INSERT_SQL": None,
    # 충돌 쌍의 목록과 관계의 목록: 양쪽 문서에 열람 조각을 따로 넣음. 제목 · 등급 · 부서만 읽음
    "CONFLICT_PAIRS_SQL": ("{seen_a}", "{seen_b}"),
    "RELATIONS_SQL": ("{visible}", "{subject_open}", "{object_open}"),
    # 관계 종류마다 이 화면에서 볼 수 있는 관계의 수만
    "RELATION_TYPES_SQL": ("{visible}",),
    # 지식의 할 일: `seen_sql` 이 앞의 글 바로 뒤에 `view_sql` 을 잇고, 뒤의 글은 늘 그것과 함께 걸림
    "TASK_DOCS_SQL": None,
    "TASK_KEPT_SQL": None,
    # 부른 것에 든 닫힌 문서: 감사에 적을 번호와 등급만 읽고 응답에 내지 않음
    "UNSEEN_DOCS_SQL": ("{open}",),
    # 부서 목록: 소관 문서의 수(볼 수 있는 것만). 추천할 문서의 소관 부서(할 일에 적고 응답에 내지 않음), `seen_sql` 을 지난 할 일의 제목
    "DEPARTMENTS_SQL": ("{seen}",),
    "OWNERS_SQL": None,
    # 문서의 머리말에서 용어 한 줄만
    "HEADER_TERMS_SQL": ("{seen}",),
    "TASK_TITLES_SQL": None,
    # 게시하는 쪽이 여는 "다시 확인": 등록된 쌍의 번호 · 부서만 읽고 응답에 내지 않음
    # 문서의 열람 값 · 소관을 바꿀 때: 등록된 쌍의 상대 문서에서 등급 · 부서만 읽어 우선하는 쪽이 달라지는지 봄. 응답에 내지 않음
    "PRIORITY_PAIRS_SQL": None,
    "REGISTERED_PAIRS_SQL": ("{derivable}", "{other_derivable}"),
    # 쪼갠 사내 문서가 하나라도 있는지(참 · 거짓)만. 문서 번호 · 본문은 읽지 않음. 응답에 나가는 것은 관리자가 쪼개는 숫자를 바꿔 저장할 때의 `409` 하나
    "HAS_CHUNKS": None,
}
BODYLESS = ("DISCOVERABLE_SQL", "DENIED_SQL", "LINEAGE_SQL", "RESTRICTED_SQL", "AVAILABLE_PACKS_SQL", "DATA_VERSION_SQL", "FINGERPRINT_SQL", "CONCEPTS_SQL",  # 본문(chunk · raw_markdown)을 읽지 않는 예외
            "ADMIN_CONCEPTS_SQL", "RELATED_DOCS_SQL", "SOURCE_LOCK_SQL", "CANDIDATES_SQL", "SOURCE_SEEN_SQL", "SOURCE_DOC_SQL",
            "DOCUMENT_LOCK_SQL", "PAIR_INSERT_SQL", "CONFLICT_PAIRS_SQL", "RELATIONS_SQL", "RELATION_TYPES_SQL", "DEPARTMENTS_SQL", "OWNERS_SQL", "TASK_TITLES_SQL", "UNSEEN_DOCS_SQL", "TASK_DOCS_SQL", "TASK_KEPT_SQL", "PRIORITY_PAIRS_SQL", "REGISTERED_PAIRS_SQL")


ADMIN_DOCS_MODULES = frozenset({"documents/admin/common.py", "rag_shared/version_lookup.py"})


def _scan_sql_acl_slots(entries):
    checked, admin_checked, exempted, violations = 0, 0, {}, []  # 위반은 모아서 한 번에 실패(첫 위반에서 멈추면 뒤 위반이 가려짐)
    for name, tree in entries:  # 앱 전체(knowledge_engine 밖에서 문서를 읽는 SQL 도 잡음)
        assigned = {id(n.value): t.id for n in ast.walk(tree) if isinstance(n, ast.Assign)
                    for t in n.targets if isinstance(t, ast.Name)}
        fparts = {id(p) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for p in n.values}  # f-string 조각은 f-string 으로 한 번만 셈
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):  # f-string SQL 은 조각 자리를 감출 수 있어 막음
                text = "".join(p.value for p in node.values if isinstance(p, ast.Constant) and isinstance(p.value, str))
                if READS_DOCS.search(text):
                    violations.append(f"{name}:{node.lineno} f-string 으로 chunks·documents 를 읽음")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in fparts:
                if not READS_DOCS.search(node.value):
                    continue
                if name in ADMIN_DOCS_MODULES:
                    if "{scope}" in node.value:
                        admin_checked += 1
                    else:
                        violations.append(f"{name}:{node.lineno} 관리 소관 조각 자리({{scope}})가 없음")
                    continue
                var = assigned.get(id(node))
                if var in EXEMPT:
                    slots = (EXEMPT[var],) if isinstance(EXEMPT[var], str) else EXEMPT[var] or ()
                    if any(slot not in node.value for slot in slots):
                        violations.append(f"{name}:{node.lineno} {var}")
                    if var in BODYLESS and re.search(r"\b(chunk|raw_markdown)\b", node.value):
                        violations.append(f"{name}:{node.lineno} {var} 본문을 읽음 — 본문을 읽지 않는 예외(설계 §3 K3)")
                    exempted.setdefault(var, []).append(f"{name}:{node.lineno}")
                    continue
                if "{where}" in node.value:
                    checked += 1
                else:
                    violations.append(f"{name}:{node.lineno} 열람 조각 자리({{where}})가 없음")
    return checked, admin_checked, exempted, violations


def test_sql_reading_chunks_or_documents_has_acl_slot():
    checked, admin_checked, exempted, violations = _scan_sql_acl_slots(trees())
    # 예외 이름은 저장소에서 꼭 한 곳: 다른 파일의 같은 이름 SQL 이 함께 빠지지 않게(예외가 적용되는 지점에서 셈)
    violations += [f"{var} 예외가 {len(at)}곳에 적용됨(한 곳이어야 함): {', '.join(at)}"
                   for var in EXEMPT if len(at := exempted.get(var, [])) != 1]
    assert not violations, "\n".join(violations)
    assert checked >= 7  # 키워드·벡터·대표 청크·그래프 출처·그래프 항목·원문 판 목록·원문 본문
    if (DOCUMENTS / "admin" / "common.py").is_file():
        assert admin_checked >= 1
    assert set(exempted) == set(EXEMPT)  # 예외 목록이 실제 SQL 을 가리킴


def test_admin_sql_scope_rule_is_restricted_to_admin_module():
    """문서 관리 SQL(`documents/admin/common.py` · `rag_shared/version_lookup.py`)은 `{scope}` 자리를 강제하고, 그 밖의 파일은 `{scope}` 로 `{where}` 를 우회하지 못함."""
    admin_mod = "documents/admin/common.py"
    _, admin_ok, _, v_ok = _scan_sql_acl_slots([(admin_mod, ast.parse('Q = "SELECT doc_id FROM document d WHERE {scope}"'))])
    assert admin_ok == 1 and v_ok == []

    _, _, _, v_missing = _scan_sql_acl_slots([(admin_mod, ast.parse('Q = "SELECT doc_id FROM document d WHERE d.doc_id = $1"'))])
    assert len(v_missing) == 1 and "{scope}" in v_missing[0]

    _, _, _, v_where_in_admin = _scan_sql_acl_slots([(admin_mod, ast.parse('Q = "SELECT doc_id FROM document d WHERE {where}"'))])
    assert len(v_where_in_admin) == 1 and "{scope}" in v_where_in_admin[0]

    _, _, _, v_fstring = _scan_sql_acl_slots([(admin_mod, ast.parse('Q = f"SELECT doc_id FROM document d WHERE {scope}"'))])
    assert len(v_fstring) == 1 and "f-string" in v_fstring[0]

    for other_mod in ("documents/service.py", "documents/admin/queries.py"):
        _, _, _, v_other = _scan_sql_acl_slots([(other_mod, ast.parse('Q = "SELECT doc_id FROM document d WHERE {scope}"'))])
        assert len(v_other) == 1 and "{where}" in v_other[0]


def imported(tree) -> list[tuple[int, str]]:
    """(줄, 모듈) 목록. `from a.b import c` 는 a.b 와 a.b.c 둘 다(c 가 모듈일 수 있음)."""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [(node.lineno, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""  # 상대 import(from . import x)는 모듈이 없음
            out += [(node.lineno, m) for m in (base, *(f"{base}.{a.name}" for a in node.names))]
    return out


def test_no_generation_llm_import():
    # LLM 클라이언트(rag_shared.llm)·openai·qa 를 어떤 import 모양으로 써도 잡는지(qa 계획 4.2). qa 는 LLM 을 쓰는 쪽이라 검사 대상 밖
    for src in ("import openai", "from openai import AsyncOpenAI", "from rag_shared.llm import LLMClient", "import rag_shared.llm",
                "from rag_shared import llm", "from rag_shared import llm_config", "from rag_shared.llm_policy import InputScope",
                "from rag_api import qa", "import rag_api.qa.service", "from . import llm"):
        assert any(LLM_MODULES.search(m) for _, m in imported(ast.parse(src))), src
    for src in ("from rag_api.shared import config", "from rag_api.knowledge_engine.types import RetrievalQuery"):
        assert not any(LLM_MODULES.search(m) for _, m in imported(ast.parse(src))), src
    names = [name for name, _ in trees(KE, SEARCH, DOCUMENTS)]
    assert {"search/service.py", "knowledge_engine/engine.py", "documents/service.py"} <= set(names)
    for name, tree in trees(KE, SEARCH, DOCUMENTS):
        for lineno, m in imported(tree):
            assert not LLM_MODULES.search(m), f"{name}:{lineno} {m}"
    # 검색이 쓰는 공용 함수를 거쳐서도 닿지 않게: 공용에서 LLM 을 부르는 것은 llm*.py 뿐(openai 는 임베딩도 씀)
    for name, tree in trees(SHARED):
        if not name.startswith("rag_shared/llm"):
            found = [m for _, m in imported(tree) if LLM_MODULES.search(m)]
            assert not found or name == "rag_shared/embedding.py" and all(m.startswith("openai") for m in found), f"{name} {found}"


def test_loading_the_search_loads_no_llm_client():
    """import 를 몇 번 거쳐 닿는 길까지: 위의 검사는 그 파일이 직접 적은 import 만 봄. 설정 · 정책 모듈은 앱의 `Config` 가 써서 실림."""
    code = ("import sys, rag_api.search.service, rag_api.search.archive, rag_api.knowledge_engine.engine, rag_api.documents.service;"
            " print(sorted({'rag_shared.llm', 'rag_shared.llm_transport', 'anthropic'} & set(sys.modules)))")
    done = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(APP.parent)}, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def uses_audit_sql(name: str, text: str) -> bool:
    if not re.search(r"\bauth_audit_log\b", text, re.I):
        return False
    # 가드 검증에서 regclass 상수는 트리거 소속 테이블의 OID다.
    # 이 참조 하나만 제거한 뒤 같은 문장에 남은 감사 테이블 접근도 검사한다.
    if (name == "rag_shared/db_contract_v24.py"
            and "JOIN pg_catalog.pg_trigger" in text and "JOIN pg_catalog.pg_proc" in text
            and not re.search(r"\b(INSERT|UPDATE|DELETE|MERGE|EXECUTE)\b", text, re.I)):
        text = text.replace("'public.auth_audit_log'::regclass", "", 1)
    return bool(re.search(r"\bauth_audit_log\b", text, re.I)
                and re.search(r"\b(SELECT|INSERT|UPDATE|DELETE|MERGE)\b", text, re.I))


def test_audit_trigger_oid_does_not_exempt_audit_data_access():
    guard = "rag_shared/db_contract_v24.py"
    catalog = ("SELECT 'public.auth_audit_log'::regclass FROM pg_catalog.pg_class c "
               "JOIN pg_catalog.pg_trigger t ON t.tgrelid=c.oid JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid")
    assert not uses_audit_sql(guard, catalog)
    assert uses_audit_sql("rag_shared/other.py", catalog)
    assert uses_audit_sql(guard, catalog + " JOIN public.auth_audit_log a ON true")
    for query in ("SELECT * FROM public.auth_audit_log", "INSERT INTO auth_audit_log DEFAULT VALUES",
                  "UPDATE public.auth_audit_log SET action = 'login'", 'DELETE FROM public."auth_audit_log"'):
        assert uses_audit_sql(guard, query)
        assert uses_audit_sql(guard, catalog + "; " + query)


def test_body_has_no_account_writes_and_audit_sql_lives_in_audit_module():
    """올라가는 본체가 `user_account` 를 고치는 것은 역할 · 이용 종료일 · 바로 끄기 · 되살리기 · 겸직뿐이고(그 밖은 인증 모듈 몫, 새벽에 끄는 것은 DB 함수), 감사 로그 SQL 은 rag_shared/audit.py 에만(인증분리 계획 1.3, 두 앱이 같이 씀).
    문자열 SQL 을 AST 로 훑음."""
    users_write = re.compile(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+user_account\b", re.I)
    ours = {("accounts/changes.py", f"UPDATE user_account SET {what} WHERE user_id = $1")
            for what in ("role = $2", "access_end_date = $2", "status = 'inactive'", "status = 'active', access_end_date = $2")}
    ours.add(("accounts/dept_access.py", "UPDATE user_account SET extra_depts = $2 WHERE user_id = $1"))
    hits = {"users": set(), "audit": set()}
    for name, tree in trees():
        for node in ast.walk(tree):
            text = ("".join(p.value for p in node.values if isinstance(p, ast.Constant) and isinstance(p.value, str))
                    if isinstance(node, ast.JoinedStr) else node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else "")
            if users_write.search(text):
                hits["users"].add((name, text.strip().splitlines()[-1]))  # 겸직은 한시 열람을 함께 거두는 문장의 끝줄
            if uses_audit_sql(name, text):
                hits["audit"].add(name)
    assert hits == {"users": ours, "audit": {"rag_shared/audit.py"}}


def test_body_does_not_import_the_local_auth_package():
    """본체는 인증 구현을 모름: 인증 모듈이 본체를 바깥에서 꽂을 뿐이라 방향이 거꾸로 되면 안 됨(인증분리 계획 1.1)."""
    for name, tree in trees():
        for lineno, m in imported(tree):
            assert not m.startswith("rag_api_local_auth"), f"{name}:{lineno} {m}"


def test_tests_do_not_import_conftest():
    """tests/unit · tests/integration 두 conftest 는 같은 모듈 이름 `conftest`(__init__.py 없음)라 `from conftest import` 는
    수집 순서에 따라 다른 쪽을 가져감. 시험 공용 값 · 도우미는 conftest 밖 모듈(asgi_client · integration_common)에 둠."""
    tests = Path(__file__).parents[1]
    found = [f"{f.relative_to(tests)}:{line}" for f in sorted(tests.rglob("*.py"))
             for line, m in imported(ast.parse(f.read_text(encoding="utf-8"))) if m == "conftest" or m.startswith("conftest.")]
    assert found == []


def _is_s3_sdk_module(name: str) -> bool:
    return name in ("boto3", "botocore") or name.startswith(("boto3.", "botocore."))


def _is_pipeline_storage_module(name: str) -> bool:
    return name == "rag_pipeline.storage" or name.startswith("rag_pipeline.storage.")


def _is_pipeline_storage_s3_module(name: str) -> bool:
    return name == "rag_pipeline.storage.s3" or name.startswith("rag_pipeline.storage.s3.")


def _dynamic_imports(tree) -> list[tuple[int, str]]:
    """문자열 기반 동적 import(`importlib.import_module` · `__import__`)의 첫 문자열 인자를 추출한다."""
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        callee = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if callee not in ("__import__", "import_module"):
            continue
        name_arg = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "name"), None)
        if not (isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str)):
            continue
        target = name_arg.value
        if callee == "import_module" and target.startswith("."):
            pkg_arg = (
                node.args[1]
                if len(node.args) > 1
                else next((kw.value for kw in node.keywords if kw.arg == "package"), None)
            )
            if isinstance(pkg_arg, ast.Constant) and isinstance(pkg_arg.value, str):
                suffix = target.lstrip(".")
                target = f"{pkg_arg.value}.{suffix}" if suffix else pkg_arg.value
        out.append((node.lineno, target))
    return out


def _storage_imports(tree) -> list[tuple[int, str]]:
    return imported(tree) + _dynamic_imports(tree)


def test_storage_imports_stay_behind_pipeline_s3_adapter():
    """헥사고날 저장소 경계(§2.8): rag_api·rag_shared 는 boto3·botocore·rag_pipeline.storage 를 import 하지 않고,
    rag_pipeline 안에서 boto3·botocore import 는 storage/s3.py 하나뿐이다(정적 import + 동적 문자열 import 포함)."""
    for src in (
        "import boto3",
        "from boto3 import client",
        "import botocore.exceptions",
        "from botocore.config import Config",
        'importlib.import_module("boto3")',
        'import_module("botocore.exceptions")',
        'importlib.import_module(name="boto3.session")',
        '__import__("boto3")',
        'builtins.__import__("botocore.config")',
    ):
        assert any(_is_s3_sdk_module(m) for _, m in _storage_imports(ast.parse(src))), src
    for src in (
        "import rag_pipeline.storage",
        "from rag_pipeline import storage",
        "from rag_pipeline.storage import ports",
        "from rag_pipeline.storage.s3 import S3Storage",
        'importlib.import_module("rag_pipeline.storage.s3")',
        'importlib.import_module(".s3", package="rag_pipeline.storage")',
        '__import__("rag_pipeline.storage")',
    ):
        assert any(_is_pipeline_storage_module(m) for _, m in _storage_imports(ast.parse(src))), src
    for src in (
        "import rag_pipeline.storage.s3",
        "from rag_pipeline.storage import s3",
        "from rag_pipeline.storage.s3 import ClientError",
        'importlib.import_module("rag_pipeline.storage.s3")',
        'importlib.import_module(".s3", package="rag_pipeline.storage")',
        '__import__("rag_pipeline.storage.s3")',
    ):
        assert any(_is_pipeline_storage_s3_module(m) for _, m in _storage_imports(ast.parse(src))), src
    assert not any(
        _is_pipeline_storage_s3_module(m)
        for _, m in _storage_imports(ast.parse("from rag_pipeline.storage import build_original_store"))
    )
    for src in (
        "from rag_pipeline.config import Config",
        "from rag_shared.errors import ApiError",
        'importlib.import_module("json")',
        '__import__("hashlib")',
    ):
        assert not any(_is_s3_sdk_module(m) or _is_pipeline_storage_module(m) for _, m in _storage_imports(ast.parse(src))), src

    for name, tree in trees(APP, SHARED):
        for lineno, m in _storage_imports(tree):
            assert not _is_s3_sdk_module(m), f"{name}:{lineno} {m}"
            assert not _is_pipeline_storage_module(m), f"{name}:{lineno} {m}"

    pipeline_files = list(trees(PIPELINE))
    pipeline_names = {name for name, _ in pipeline_files}
    assert {
        "rag_pipeline/storage/ports.py",
        "rag_pipeline/storage/address.py",
        "rag_pipeline/storage/s3.py",
    } <= pipeline_names
    s3_importers = {
        name
        for name, tree in pipeline_files
        for _, m in _storage_imports(tree)
        if _is_s3_sdk_module(m)
    }
    assert s3_importers == {"rag_pipeline/storage/s3.py"}
    direct_s3_adapter = [
        f"{name}:{lineno} {m}"
        for name, tree in pipeline_files
        if not name.startswith("rag_pipeline/storage/")
        for lineno, m in _storage_imports(tree)
        if _is_pipeline_storage_s3_module(m)
    ]
    assert direct_s3_adapter == []


# 운영 로그는 기술 진단만 · 사용자 ID 없음(project-facts "로그 원칙", 정책 설정화 계획 1.5). 사람이 한 일은 auth_audit_log 한 줄.
# 운영 조회 표는 늦거나 비어 있을 수 있어 검색 · 답변 · 문서 처리가 기대지 않음(ERD v2.5 411줄). 이상 기록을 지우는 것도 DB 함수로만
OPS_TABLES = re.compile(r"\b(doc_lineage_index|ops_debug_incident)\b")


def test_apps_do_not_touch_the_operators_tables():
    found = [f"{path.relative_to(APP.parent)}:{n}" for path in sorted(APP.parent.rglob("*")) if path.suffix in {".py", ".sql"} and path.relative_to(APP.parent).parts[0] != "rag_stream"  # 두 표를 쓰는 쪽
             for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if OPS_TABLES.search(line)]
    assert found == []


LOG_LEVELS = {"debug", "info", "warning", "error", "exception", "critical"}
USER_ID_NAMES = {"user_id", "actor_user_id", "uploaded_by", "decided_by", "resolved_by", "actor", "target_user_id",
                 "updated_by"}
USER_ID_TEXT = re.compile(r"(actor|user_id)=")
# apps/rag_api/auth/ 는 보안 · 인프라 몫의 로컬 임시 인증 코드(git 에 안 올림), apps/ui/ 는 프론트엔드 소관이라 이 검사 밖
LOG_SKIP = (APP / "auth", APP.parent / "ui")


def _str(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _names(sub: ast.AST) -> list:
    """이름 목록과 견줄 글: 변수 · 속성 이름, `row["user_id"]` 의 글 첨자, `extra={"user_id": …}` 의 키 글."""
    if isinstance(sub, ast.Dict):
        return [_str(k) for k in sub.keys if k is not None]
    if isinstance(sub, ast.Subscript):
        return [_str(sub.slice)]
    return [getattr(sub, "id", None) if isinstance(sub, ast.Name) else getattr(sub, "attr", None)]


def _user_id_in_log_call(node: ast.Call) -> bool:
    for part in (*node.args, *(k.value for k in node.keywords)):
        for sub in ast.walk(part):
            text = _str(sub)
            if USER_ID_NAMES.intersection(_names(sub)) or (text is not None and USER_ID_TEXT.search(text)):
                return True
    return False


def _is_log_call(node: ast.AST) -> bool:
    """`log` · `logger` · `logging` 의 수준 메서드와 `.log(...)`, `getLogger(...).<수준>(...)`."""
    func = getattr(node, "func", None)
    if not (isinstance(node, ast.Call) and isinstance(func, ast.Attribute) and func.attr in LOG_LEVELS | {"log"}):
        return False
    target = func.value
    if isinstance(target, ast.Call):
        return "getLogger" in (getattr(target.func, "id", None), getattr(target.func, "attr", None))
    return (getattr(target, "id", None) or getattr(target, "attr", None)) in ("log", "logger", "logging")


def test_operation_logs_carry_no_user_id():
    found = []
    for f in sorted(APP.parent.rglob("*.py")):
        if any(f.is_relative_to(skip) for skip in LOG_SKIP):
            continue
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if _is_log_call(node) and _user_id_in_log_call(node):
                found.append(f"{f.relative_to(APP.parent)}:{node.lineno}")
    assert not found, found


def test_user_id_log_check_catches_names_and_text():
    calls = ['log.info("x %s", ctx.user_id)', 'logger.warning("x", extra={"who": uploaded_by})',
             'log.error(f"actor={a}")', 'self.log.debug("user_id=%s", 1)']
    assert all(_user_id_in_log_call(ast.parse(c).body[0].value) for c in calls)
    assert not _user_id_in_log_call(ast.parse('log.info("x", extra={"event": "e", "trace_id": t})').body[0].value)


def _flagged(src: str) -> bool:
    call = ast.parse(src).body[0].value
    return _is_log_call(call) and _user_id_in_log_call(call)


@pytest.mark.parametrize("src", [  # 검토(W0 P3-2)가 찾은 빠짐 꼴
    'log.info("x", extra={"user_id": uid})', 'log.info("x", extra={"user": row["user_id"]})',
    'log.info("by {}".format(row["uploaded_by"]))', 'log.info("by %s", actor)', 'log.info("x %s", target_user_id)',
    'log.info("x %s", updated_by)', 'logging.info("x %s", ctx.user_id)',
    'logging.getLogger(__name__).info("x %s", ctx.user_id)', 'log.log(logging.INFO, "x %s", ctx.user_id)',
])
def test_user_id_log_check_catches_the_reviewed_gaps(src):
    assert _flagged(src)


def test_user_id_log_check_leaves_other_calls():
    assert not _flagged('math.log(user_id)') and not _flagged('log.info("x", extra={"key": key, "version": v})')


def test_where_storage_is_deleted_from():
    """저장소에서 지우는 곳(저장소 독립 계획 2.0): 문서 이력, 모델 교체의 백업, 자기가 쓴 확인용 파일(`can_delete_own`), 그리고 퇴사자 폐기의 원본과 보관본.
    원본은 전용 열쇠로 연 저장소(`remover`)로만 지우고, 원본과 보관본의 지우기를 부르는 곳은 폐기 하나."""
    # 받는 쪽의 이름을 가리지 않음: `source.delete(…)` 도 저장소일 수 있음. 저장소가 아닌 것의 `delete` 가 생기면 그 파일을 여기서 가름
    deletes = {(name, ast.unparse(node.value)) for name, tree in trees(PIPELINE) for node in ast.walk(tree)
               if isinstance(node, ast.Attribute) and node.attr == "delete"}
    assert deletes == {("rag_pipeline/storage/lineage_lake.py", "self.storage"), ("rag_pipeline/storage/model_swap.py", "self._storage"),
                       ("rag_pipeline/storage/ports.py", "storage"),
                       ("rag_pipeline/storage/archive.py", "self.storage"), ("rag_pipeline/storage/original.py", "remover")}
    removers = {name for name, tree in trees(PIPELINE) for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "remove"
                and ast.unparse(node.value).endswith(("archive", "original", "store"))}
    assert removers == {"rag_pipeline/offboarding/places.py"}
