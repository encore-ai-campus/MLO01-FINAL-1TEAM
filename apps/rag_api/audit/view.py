"""감사 로그 조회 · CSV 내려받기(audit_logs.md, 감사 조회 계획 v0.3 2 ~ 4절).

결과를 읽기 전에 같은 트랜잭션에서 `audit_log_view` 를 먼저 쓰고(audit.md §3), 커밋이 확인된 뒤에만 응답을 만듭니다.
감사 INSERT 거부(42501) · DB · 커밋 오류는 모두 503 이라 감사 없이 결과가 나가지 않습니다.
"""
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID

import asyncpg

from rag_api.contracts.audit_logs import (
    AUDIT_EXPORT_MAX_ROWS, EXPORT_COLUMNS, AuditActor, AuditExportQuery, AuditLogItem, AuditLogListResponse, AuditLogQuery,
    audit_cursor, export_filename,
)
from rag_api.contracts.common import ApiError
from rag_api.shared.csv_export import CsvResponse, RowLimitExceeded, write_csv
from rag_shared.audit import LogQuery, fetch_logs, iter_logs, partition_ranges, record
from rag_shared.current_version import KST, kst_date_range, quarter_start


@dataclass(frozen=True)
class Viewer:
    user_id: UUID
    trace_id: str
    ip: str | None


def outside_field(ranges: list[tuple[datetime, datetime]], start: datetime, end: datetime, now: datetime) -> str | None:
    """`[start, end)` 가 정책 범위(지금 UTC 분기 포함 앞 3분기 시작 ~ 한국 날짜 오늘의 끝)이면서 붙은 정규 파티션에
    모두 덮이는지. 아니면 422 의 `error.field`(시작이 밖이면 `from`, 그 밖은 `to`). DEFAULT 파티션으로 보관 분기를 추정하지 않음."""
    now = now.astimezone(UTC)
    index = now.year * 4 + (now.month - 1) // 3
    today = now.astimezone(KST).date()
    reach = start
    for lo, hi in sorted(ranges):
        if lo > reach:
            break
        reach = max(reach, hi)
    if start < quarter_start(index - 3) or reach == start:
        return "from"
    if end > kst_date_range(today, today)[1] or reach < end:
        return "to"
    return None


async def _check_period(conn, start: datetime, end: datetime) -> None:
    if field := outside_field(await partition_ranges(conn), start, end, datetime.now(UTC)):
        raise ApiError(422, "VALIDATION_FAILED", f"{field}: PG 에 있는 최근 4분기 밖의 날짜입니다.", {"field": field})


@asynccontextmanager
async def _audited(pool, query: AuditExportQuery, viewer: Viewer, export: bool) -> AsyncIterator[tuple]:
    """기간 확인 → `audit_log_view` → 본문(호출자)을 한 트랜잭션에서. 연결과 조회 조건(이번 감사 행 제외, `size` 는 호출자)을 넘김."""
    start, end = query.window()
    detail = {**query.conditions(), "trace_id": viewer.trace_id, **({"export": True} if export else {})}
    try:
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
            await _check_period(conn, start, end)
            own = await record(conn, "audit_log_view", viewer.user_id, None, detail, viewer.ip)
            yield conn, LogQuery(start, end, query.filters(), own, 0)
    except asyncpg.PostgresError as exc:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "감사 조회 기록을 남기지 못해 결과를 내지 않았습니다. 잠시 뒤 다시 시도해 주세요.") from exc


def _item(row) -> AuditLogItem:
    actor = None if row["actor_user_id"] is None else AuditActor(
        user_id=row["actor_user_id"], name=row["actor_name"], dept_code=row["actor_dept"], role=row["actor_role"])
    return AuditLogItem(log_id=row["log_id"], created_at=row["created_at"].astimezone(KST), action=row["action"],
                        actor=actor, target_user_id=row["target_user_id"], ip_address=row["ip_address"],
                        detail=json.loads(row["detail_json"]))


async def list_logs(pool, query: AuditLogQuery, viewer: Viewer) -> AuditLogListResponse:
    after = query.cursor_key(*query.window())
    async with _audited(pool, query, viewer, export=False) as (conn, scope):
        rows = await fetch_logs(conn, replace(scope, size=query.limit + 1, after=after))
    page = rows[:query.limit]
    next_cursor = audit_cursor(page[-1]["created_at"], page[-1]["log_id"]) if len(rows) > len(page) else None
    return AuditLogListResponse(logs=[_item(row) for row in page], next_cursor=next_cursor, trace_id=viewer.trace_id)


async def _csv_rows(cursor):
    async for row in cursor:
        yield (row["created_at"].astimezone(KST).isoformat(), row["action"], row["actor_user_id"], row["actor_name"],
               row["actor_dept"], row["target_user_id"], row["ip_address"], row["detail_json"])


async def export_logs(pool, query: AuditExportQuery, viewer: Viewer) -> CsvResponse:
    """상한 + 1 행이면 감사까지 되돌리고 422. 파일은 커밋이 확인된 뒤에만 응답으로 넘기고, 실패하면 닫음."""
    file = None
    try:
        async with _audited(pool, query, viewer, export=True) as (conn, scope):
            cursor = iter_logs(conn, replace(scope, size=AUDIT_EXPORT_MAX_ROWS + 1))
            file = await write_csv(EXPORT_COLUMNS, _csv_rows(cursor), AUDIT_EXPORT_MAX_ROWS)
    except RowLimitExceeded:
        raise ApiError(422, "VALIDATION_FAILED", f"to: 한 번에 {AUDIT_EXPORT_MAX_ROWS}행까지 내려받습니다. 기간 · 조건을 좁혀 주세요.",
                       {"field": "to"}) from None
    except BaseException:
        if file is not None:
            file.close()
        raise
    return CsvResponse(file, export_filename(query.from_, query.to))
