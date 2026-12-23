"""Column UPDATE for columns the server DB may not grant to `rag_app` yet (9-route plan v0.2 0.2).

Only changed columns are written and nothing is sent when none changed, so a PATCH that touches only granted
columns, or changes nothing, still succeeds on a server without the increment. A missing privilege on this one
statement becomes 503 with a `db.privilege_missing` log; any other 42501 (audit guards) keeps the global 500.
Raising inside the caller's transaction rolls it back, so no change and no audit row remain.
"""
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass

import asyncpg

from rag_shared.errors import ApiError
from rag_shared.sql import Sql, render

log = logging.getLogger(__name__)
IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]*")


@dataclass(frozen=True)
class RowUpdate:
    table: str
    where: Sql
    feature: str  # Korean feature name for the 503 message, e.g. "신고 처리"
    trace_id: str


def changed(current: Mapping, requested: Mapping) -> dict:
    return {name: value for name, value in requested.items() if current[name] != value}


async def update_changed(conn: asyncpg.Connection, update: RowUpdate, current: Mapping, requested: Mapping) -> dict:
    """Write the columns of ``requested`` that differ from ``current``; return what was written."""
    changes = changed(current, requested)
    if not changes:
        return changes
    names = [update.table, *changes]
    if not all(IDENTIFIER.fullmatch(name) for name in names):
        raise ValueError("table and column names must be plain identifiers")
    sets = Sql(", ".join(f"{name} = $?" for name in changes), tuple(changes.values()))
    sql, args = render(f"UPDATE {update.table} SET {{sets}} WHERE {{where}}", sets=sets, where=update.where)
    try:
        await conn.execute(sql, *args)
    except asyncpg.InsufficientPrivilegeError:
        log.error("열 수정 권한 없음 %s(%s)", update.table, ", ".join(changes),
                  extra={"event": "db.privilege_missing", "trace_id": update.trace_id, "code": "42501"})
        raise ApiError(503, "SERVICE_UNAVAILABLE", f"{update.feature} 수정 권한이 아직 서버 DB 에 없습니다") from None
    return changes
