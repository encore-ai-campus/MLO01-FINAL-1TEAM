"""규칙 조립 1단계: A급 보호를 한 곳으로 모은 뒤의 SQL 글 · 인자와 판정이 모으기 전(`64dd4096`)과 같은지 고정 파일로 대조.

고정 파일은 모으기 전 코드에서 `PYTHONPATH=apps python tests/unit/test_protection_before.py > tests/fixtures/protection_before.json` 으로 떴다.
"""
import itertools
import json
from datetime import UTC, date, datetime
from pathlib import Path

from rag_api.auth.context import AuthContext
from rag_api.documents.admin.access import _review_access
from rag_api.documents.service import header_allows
from rag_api.knowledge_engine.acl import acl_predicate, visible_predicate, visible_set
from rag_pipeline.document_lookup import DocInfo
from rag_pipeline.ingestion import _can_see
from rag_shared.policy.protection import Gate, read_shield
from rag_shared.policy.protection_sql import not_outside_sql

FIXTURE = Path(__file__).parents[1] / "fixtures" / "protection_before.json"
ROLES = ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
PLACES = (("HR", ()), ("FIN", ("HR",)), ("LGL", ()), (None, ()))
DOCS = (("A", ["HR"]), ("A", ["LGL", "OPS"]), ("B", ["HR"]), ("B", ["LGL", "OPS"]), ("C", ["ALL_EMP"]), ("D", ["PUBLIC"]))
HEADS = ("security_level: A\nallowed_depts: [HR]", "security_level: A\nallowed_depts: [LGL]", "security_level: A\nallowed_depts: [ALL_EMP]",
         "security_level: A\nallowed_depts: HR", "security_level: B\nallowed_depts: [HR]", "security_level: C\nallowed_depts: [ALL_EMP]",
         "security_level: Z\nallowed_depts: [LGL]", "allowed_depts: [HR]", "allowed_depts: [ALL_EMP]", "[")
PACKS, TODAY = ["base", "it_service"], date(2026, 12, 26)


def _people():
    for status, role, (dept, extra) in itertools.product(("ACTIVE", "PENDING"), ROLES, PLACES):
        yield AuthContext(principal_type="user", status=status, role=role, dept_code=dept, extra_depts=list(extra), active_pack="it_service",
                          snapshot_at=datetime(2026, 12, 26, tzinfo=UTC))
    for kind in ("system", "anonymous"):
        yield AuthContext(principal_type=kind, active_pack="it_service", snapshot_at=datetime(2026, 12, 26, tzinfo=UTC))


def _sql(ctx) -> list:
    return [[sql.text, json.loads(json.dumps(sql.args, default=str))] for sql in (
        *(acl_predicate(ctx, PACKS, TODAY, gate=gate) for gate in (Gate.READ, Gate.DERIVE)),
        *(visible_predicate(ctx, PACKS, "x", gate=gate) for gate in (Gate.READ, Gate.DERIVE)), not_outside_sql(ctx))]


def _header(ctx, level: str, head: str) -> bool:
    return header_allows(head, visible_set(ctx), read_shield(ctx), level)


def snapshot() -> dict:
    """사람마다: SQL 조각 다섯, 문서 × 머리말의 지난 판 열람(1 · 0), 검수 화면 사유(첫 글자, 막히면 대문자), 올리기에서 보이는 문서."""
    people = []
    for ctx in _people():
        header = review = ""
        for (level, depts), lines in itertools.product(DOCS, HEADS):
            head = f"---\n{lines}\n---\n본문"
            header += str(int(_header(ctx, level, head)))
            blocked, reason = _review_access(ctx, {"security_level": level, "allowed_depts": depts, "dept_owner": "HR"}, {"head": head})
            code = (reason or ".")[0]
            review += code.upper() if blocked else code
        seen = "".join(str(int(_can_see(ctx, DocInfo("HR", tuple(depts), level)))) for level, depts in DOCS)
        who = [ctx.principal_type, ctx.status, ctx.role, ctx.dept_code, ctx.extra_depts]
        people.append({"who": who, "sql": _sql(ctx), "header": header, "review": review, "can_see": seen})
    return {"people": people}


def test_every_sql_and_decision_is_what_it_was_before():
    before, now = json.loads(FIXTURE.read_text(encoding="utf-8")), snapshot()
    for old, new in zip(before["people"], now["people"], strict=True):
        assert new == old, old["who"]


if __name__ == "__main__":
    print(json.dumps(snapshot(), ensure_ascii=False, indent=0))
