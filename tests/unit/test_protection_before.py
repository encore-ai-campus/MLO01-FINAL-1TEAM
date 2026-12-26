"""판정을 `document_view` 한 곳으로 옮긴 뒤에도 옮기기 전(`64dd4096` 에서 뜬 고정 파일)과 같은지. SQL 은 글이 달라져 실제 DB 에서 견줌."""
import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

from rag_api.auth.context import AuthContext
from rag_api.documents.admin.access import _review_access
from rag_pipeline.document_lookup import DocInfo
from rag_pipeline.ingestion import _can_see
from rag_shared.policy.document_view import can_view_version, version_level, viewer
from rag_shared.version_header import header_or_empty, split_header

FIXTURE = Path(__file__).parents[1] / "fixtures" / "protection_before.json"
ROLES = ("ADMIN", "DEPT_MANAGER", "EMPLOYEE", "NEW_HIRE")
PLACES = (("HR", ()), ("FIN", ("HR",)), ("LGL", ()), (None, ()))
DOCS = (("A", ["HR"]), ("A", ["LGL", "OPS"]), ("B", ["HR"]), ("B", ["LGL", "OPS"]), ("C", ["ALL_EMP"]), ("D", ["PUBLIC"]))
HEADS = ("security_level: A\nallowed_depts: [HR]", "security_level: A\nallowed_depts: [LGL]", "security_level: A\nallowed_depts: [ALL_EMP]",
         "security_level: A\nallowed_depts: HR", "security_level: B\nallowed_depts: [HR]", "security_level: C\nallowed_depts: [ALL_EMP]",
         "security_level: Z\nallowed_depts: [LGL]", "allowed_depts: [HR]", "allowed_depts: [ALL_EMP]", "[")


def _people():
    for status, role, (dept, extra) in itertools.product(("ACTIVE", "PENDING"), ROLES, PLACES):
        yield AuthContext(principal_type="user", status=status, role=role, dept_code=dept, extra_depts=list(extra), active_pack="it_service",
                          snapshot_at=datetime(2026, 12, 26, tzinfo=UTC))
    for kind in ("system", "anonymous"):
        yield AuthContext(principal_type=kind, active_pack="it_service", snapshot_at=datetime(2026, 12, 26, tzinfo=UTC))


def _header(ctx, level: str, head: str) -> bool:
    return can_view_version(viewer(ctx), header_or_empty(head), level)


def _without_the_broken_header(marks: str) -> str:
    """A급인데 전 직원에게 열렸다고 적은 틀린 머리말(DB 는 이런 문서를 받지 않음)은 뺌: 전에는 직원의 지난 판만 열리고 검수는 막혀 자리마다 달랐음. 이제 모두 닫힘."""
    pairs = itertools.product(DOCS, HEADS)
    return "".join(mark for mark, ((level, _), lines) in zip(marks, pairs, strict=True)
                   if version_level(split_header(f"---\n{lines}\n---\n")[0], level) != "A" or "ALL_EMP" not in lines)


def snapshot() -> dict:
    """사람마다: 문서 × 머리말의 지난 판 열람(1 · 0), 검수 화면 사유(첫 글자, 막히면 대문자), 올리기에서 보이는 문서."""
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
        people.append({"who": who, "header": header, "review": review, "can_see": seen})
    return {"people": people}


def test_every_decision_is_what_it_was_before():
    before, now = json.loads(FIXTURE.read_text(encoding="utf-8")), snapshot()
    for old, new in zip(before["people"], now["people"], strict=True):
        assert new["who"] == old["who"]
        active = new["who"][1] == "ACTIVE"  # 승인 전은 올리기와 문서 관리의 입구에서 막혀 그 판정에 오지 않음
        assert not active or new["can_see"] == old["can_see"]
        for screen in ("header", "review") if active else ("header",):
            assert _without_the_broken_header(new[screen]) == _without_the_broken_header(old[screen]), (old["who"], screen)
