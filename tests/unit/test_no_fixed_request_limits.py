"""시작할 때 굳는 요청 한도가 다시 생기지 않게: 앱 코드의 길이 · 크기 · 개수 상한은 아래 형식 값뿐(회사 정책은 request_limits 설정)."""
import ast
from pathlib import Path

APPS = Path(__file__).parents[2] / "apps"
BOUNDS = {"max_length", "le", "lt", "max_body_size"}
# (파일, 적힌 상한) → 회사 정책이 아닌 이유. 새 줄을 더하기 전에 request_limits 에 넣을 값인지 먼저 봄
DB_WIDTH = "DB 열 폭(source_check)"
ALLOWED = {
    ("rag_api/accounts/contracts.py", "max_length=NAME_MAX"): "user_account.name VARCHAR(64)",
    ("rag_api/accounts/contracts.py", "max_length=DEPT_CODE_MAX"): DB_WIDTH,
    ("rag_api/accounts/contracts.py", "max_length=PAGE_MAX"): "한 번에 더하거나 뺄 겸직 부서. 실제 있는 부서인지는 따로 보고, 배열이 끝없이 길어지지 않게만 막음",
    ("rag_api/accounts/contracts.py", "le=PAGE_MAX"): "계정 찾기 한 쪽의 상한. request_limits 는 모든 칸을 적는 설정이라 칸을 더하면 회사가 저장한 값이 틀린 값이 됨",
    ("rag_api/adapters/mcp/endpoint.py", "max_body_size=maxsize"): "APP 한도를 풀고 _Endpoint 가 요청의 한도로 감쌈",
    ("rag_api/adapters/rest/admin_ontology.py", "max_length=64"): "ontology_concept.concept_id VARCHAR(64)",
    ("rag_api/adapters/rest/admin_policies.py", "max_length=64"): "system_setting.setting_key VARCHAR(64)",
    ("rag_api/adapters/rest/deps.py", "max_length=DOC_ID_MAX"): DB_WIDTH,
    ("rag_api/adapters/rest/deps.py", "max_length=DEPT_CODE_MAX"): DB_WIDTH,
    ("rag_api/adapters/rest/public.py", "max_length=DOC_VERSION_MAX"): DB_WIDTH,
    ("rag_api/adapters/rest/public.py", "max_length=CHUNK_ID_MAX"): DB_WIDTH,
    ("rag_api/auth/account_operations.py", "max_length=64"): "user_account.name VARCHAR(64), 로컬 임시 인증",
    ("rag_api/auth/account_operations.py", "max_length=32"): "user_account.dept_code VARCHAR(32), 로컬 임시 인증",
    ("rag_api/contracts/audit_logs.py", "max_length=DOC_ID_MAX"): DB_WIDTH,
    ("rag_api/contracts/audit_logs.py", "max_length=64"): "서버가 만드는 커서(시각 26자 + | + UUID 36자)",
    ("rag_api/contracts/documents_admin.py", "max_length=DEPT_CODE_MAX"): DB_WIDTH,
    ("rag_api/contracts/feedback.py", "max_length=CHUNK_ID_MAX"): DB_WIDTH,
    ("rag_api/contracts/feedback_review.py", "max_length=100"): "answer_feedback.useful_chunk_ids 의 DB CHECK. 실제 상한은 그 답변의 후보 수(search_tuning)",
    ("rag_api/contracts/packs.py", "max_length=32"): "document.knowledge_pack VARCHAR(32)",
    ("rag_api/contracts/qa.py", "max_length=DOC_ID_MAX"): DB_WIDTH,
    ("rag_api/contracts/search.py", "max_length=len(DOC_TYPES)"): "문서 종류의 개수",
    ("rag_api/contracts/search.py", "max_length=CURSOR_MAX"): "서버가 만드는 커서",
    ("rag_api/contracts/search.py", "max_length=DOC_ID_MAX"): DB_WIDTH,
    ("rag_api/contracts/search.py", "max_length=DEPT_CODE_MAX"): DB_WIDTH,
    ("rag_api/knowledge/contracts.py", "max_length=DOC_ID_MAX"): DB_WIDTH,
    ("rag_api/knowledge/contracts.py", "max_length=CLAUSE_MAX"): "knowledge_assertion.clause_ref VARCHAR(128)",
    ("rag_api/knowledge/contracts.py", "max_length=64"): "ontology_relation_type.relation_type VARCHAR(64)",
    ("rag_api/knowledge/contracts.py", "max_length=2"): "충돌 쌍의 두 문서와 그 조항. 개수가 아니라 모양",
    ("rag_api/knowledge/department_contracts.py", "max_length=NAME_MAX"): "department.default_name VARCHAR(64)",
    ("rag_api/knowledge/department_contracts.py", "max_length=AD_GROUP_MAX"): "department.ad_group_name VARCHAR(128)",
    ("rag_api/knowledge/department_contracts.py", "max_length=FOCUS_MAX"): "부서의 핵심 용어. 배열이 끝없이 길어지지 않게만 막음(request_limits 에 칸을 더하면 회사가 저장한 값이 틀린 값이 됨)",
    ("rag_api/ontology_requests/contracts.py", "max_length=64"): "ontology_concept.concept_id VARCHAR(64)",
    ("rag_shared/policy/who.py", "max_length=DEPT_CODE_MAX"): DB_WIDTH,
    ("rag_pipeline/pack_model.py", "max_length=64"): "팩 파일의 ID, DB 열 폭",
    ("rag_pipeline/pack_model.py", "max_length=32"): "팩 파일의 판, DB 열 폭",
    ("rag_pipeline/pack_model.py", "max_length=128"): "팩 파일의 조각 ID, DB 열 폭",
    ("rag_pipeline/pack_knowledge_input.py", "max_length=128"): "팩 파일의 용어, DB 열 폭",
    ("rag_pipeline/pack_law_input.py", "max_length=128"): "팩 파일의 출처, DB 열 폭",
    ("rag_pipeline/pack_law_input.py", "max_length=255"): "팩 파일의 제목, DB 열 폭",
    ("rag_pipeline/pack_law_input.py", "le=2147483647"): "chunk_index INTEGER",
}


def _bounds() -> set[tuple[str, str]]:
    found = set()
    for app in ("rag_api", "rag_pipeline", "rag_shared"):
        for path in (APPS / app).rglob("*.py"):
            if path.parent.name == "policy_settings":  # 설정 값 자신의 범위 선언
                continue
            calls = (n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(n, ast.Call))
            found |= {(path.relative_to(APPS).as_posix(), f"{k.arg}={ast.unparse(k.value)}")
                      for call in calls for k in call.keywords if k.arg in BOUNDS}
    return found


def test_every_fixed_bound_is_a_known_format_value():
    found = _bounds()
    assert found - ALLOWED.keys() == set(), "회사가 정할 값이면 request_limits 설정으로, 형식이면 이유와 함께 허용 목록에"
    assert ALLOWED.keys() - found == set(), "사라진 줄은 허용 목록에서 뺌"
