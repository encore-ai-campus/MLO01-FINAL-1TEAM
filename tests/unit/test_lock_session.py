"""세션 잠금을 쥐는 연결이 빠짐없이 같은 설정으로 붙는지. 하나라도 빠지면 서버가 꺼졌을 때 그 잠금이 두 시간 남음."""
import ast
from pathlib import Path

import rag_pipeline

NO_SESSION_LOCK = {"age_maintenance.py", "original_reconcile.py", "salary_check.py"}  # 트랜잭션 잠금만 씀


def connections():
    root = Path(rag_pipeline.__file__).parent
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("connect", "create_pool")
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "asyncpg"):
                yield str(path.relative_to(root)), source, node


def test_every_connection_that_may_hold_a_lock_uses_the_shared_settings():
    found = {}
    for name, source, node in connections():
        settings = next((ast.unparse(k.value) for k in node.keywords if k.arg == "server_settings"), "")
        if settings.isidentifier() and settings != "LOCK_SESSION":  # 이름으로 넘기면 그 이름을 만드는 줄을 봄
            settings = next(line for line in source.splitlines() if line.strip().startswith(f"{settings} = "))
        found.setdefault(name, []).append("LOCK_SESSION" in settings)
    assert found.keys() >= {"worker.py", "main.py", "pack_store.py", "jobs/__main__.py", "chunk_history_migrate.py"}
    assert {name for name, uses in found.items() if not all(uses)} == NO_SESSION_LOCK
