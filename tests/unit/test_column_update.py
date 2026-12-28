"""권한 없는 열 UPDATE 도우미(9경로 계획 v0.2 0.2 · 0.3 절)."""
import asyncio
import logging

import asyncpg
import pytest

from rag_api.shared.column_update import RowUpdate, update_changed
from rag_shared.errors import ApiError
from rag_shared.sql import Sql

UPDATE = RowUpdate("answer_feedback", Sql("feedback_id = $? AND created_at = $?", ("f1", "t1")), "신고 처리", "adm-1")
CURRENT = {"review_status": "open", "resolution_note": None, "is_golden_candidate": False}


class Conn:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        if self.error:
            raise self.error


def run(conn, requested, update=UPDATE):
    return asyncio.run(update_changed(conn, update, CURRENT, requested))


def test_only_changed_columns_are_set():
    conn = Conn()
    written = run(conn, {"review_status": "resolved", "resolution_note": None, "is_golden_candidate": True})
    assert written == {"review_status": "resolved", "is_golden_candidate": True}
    assert conn.calls == [(
        "UPDATE answer_feedback SET review_status = $1, is_golden_candidate = $2 WHERE feedback_id = $3 AND created_at = $4",
        ("resolved", True, "f1", "t1"))]


def test_nothing_changed_sends_no_update():
    conn = Conn(asyncpg.InsufficientPrivilegeError("permission denied"))
    assert run(conn, {"review_status": "open", "resolution_note": None}) == {}
    assert conn.calls == []


def test_missing_privilege_is_503_with_log(caplog):
    conn = Conn(asyncpg.InsufficientPrivilegeError("permission denied for table answer_feedback"))
    with caplog.at_level(logging.ERROR), pytest.raises(ApiError) as raised:
        run(conn, {"resolution_note": "메모"})
    assert (raised.value.http_status, raised.value.code) == (503, "SERVICE_UNAVAILABLE")
    assert raised.value.message == "신고 처리 수정 권한이 아직 서버 DB 에 없습니다"
    record = next(r for r in caplog.records if getattr(r, "event", None) == "db.privilege_missing")
    assert record.trace_id == "adm-1" and "answer_feedback(resolution_note)" in record.getMessage()
    assert "메모" not in record.getMessage()


def test_other_db_errors_pass_through():
    conn = Conn(asyncpg.CheckViolationError("check"))
    with pytest.raises(asyncpg.CheckViolationError):
        run(conn, {"review_status": "bogus"})


@pytest.mark.parametrize("bad", [
    {"review_status; DROP TABLE x": "y"},
])
def test_identifiers_are_checked(bad):
    current = {**CURRENT, **{key: None for key in bad}}
    with pytest.raises(ValueError):
        asyncio.run(update_changed(Conn(), UPDATE, current, bad))
