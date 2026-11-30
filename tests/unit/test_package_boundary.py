"""패키지 경계: 공용 패키지 `rag_shared` 는 서버(`rag_api`)·로컬 인증을 import 하지 않음.

서버와 데이터 파이프라인이 같은 함수를 쓰되(경계 계약), 공용 쪽이 서버 코드에 묶이지 않게 합니다.
파이프라인 앱(`rag_pipeline`)을 만들면 "rag_api 는 rag_pipeline 을, rag_pipeline 은 rag_api 를 import 하지 않음"을 여기 더합니다.
"""
import ast
from pathlib import Path

SHARED = Path(__file__).parents[2] / "apps" / "rag_shared"
FORBIDDEN = ("rag_api", "rag_api_local_auth")


def test_shared_does_not_import_server_packages():
    found = []
    for f in sorted(SHARED.rglob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            found += [f"{f.name}:{node.lineno} {n}" for n in names if n.split(".")[0] in FORBIDDEN]
    assert SHARED.is_dir() and not found, found
