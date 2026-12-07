"""패키지 경계(계획 0.4): 서버(`rag_api`)와 파이프라인(`rag_pipeline`)은 서로 import 하지 않고 공용은 `rag_shared` 로만 씀.
`rag_shared` 는 둘 다(와 로컬 인증) import 하지 않음. 공용 쪽이 한 앱에 묶이지 않게 합니다."""
import ast
from pathlib import Path

import pytest

APPS = Path(__file__).parents[2] / "apps"
SERVER = ("rag_api", "rag_api_local_auth")
FORBIDDEN = {"rag_shared": (*SERVER, "rag_pipeline"), "rag_pipeline": SERVER, "rag_api": ("rag_pipeline",)}


@pytest.mark.parametrize("package", FORBIDDEN)
def test_package_does_not_import_across_the_boundary(package):
    found = []
    for f in sorted((APPS / package).rglob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            found += [f"{f.name}:{node.lineno} {n}" for n in names if n.split(".")[0] in FORBIDDEN[package]]
    assert (APPS / package).is_dir() and not found, found
