"""감사 로그 조회 · CSV 내려받기(audit_logs.md, 감사 조회 계획 v0.3 2 ~ 4절).

결과를 읽기 전에 같은 트랜잭션에서 `audit_log_view` 를 먼저 쓰고(audit.md §3), 커밋이 확인된 뒤에만 응답을 만듭니다.
감사 INSERT 거부(42501) · DB · 커밋 오류는 모두 503 이라 감사 없이 결과가 나가지 않습니다.
상세에는 문서 번호 · 사람이 쓴 사유 · 앞뒤 값이 있어 모든 문서를 다루거나 보는 사람만 받습니다(`reads_details`). 줄마다 문서를 찾아 가리지 않습니다.
"""
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

import asyncpg

from rag_api.audit.redact import AuditRedactor
from rag_api.contracts.audit_logs import (
    EXPORT_COLUMNS, AuditActor, AuditExportQuery, AuditLogItem, AuditLogListResponse, AuditLogQuery,
    audit_cursor, export_filename,
)
from rag_api.contracts.common import ApiError
from rag_api.shared.csv_export import CsvResponse, RowLimitExceeded, write_csv
from rag_shared.audit import LogQuery, fetch_logs, iter_logs, partition_ranges, record
from rag_shared.current_version import KST, kst_date_range
from rag_shared.policy.document_view import Reader, passes_unseen
from rag_shared.policy.protection import Gate


@dataclass(frozen=True)
class Viewer:
    who: Reader
    trace_id: str
    ip: str | None
    max_days: int  # 조회 기간 상한(요청에 고정한 설정 `audit_range_max_days`)
    details: bool = False  # 상세까지 받는 사람인지(`reads_details`)

    @property
    def user_id(self) -> UUID:
        return self.who.ctx.user_id


SHOWN_TO_ALL = ("via", "trace_id")  # 상세를 못 받는 사람에게도 남기는 칸: 어느 길 · 어느 요청
DOCUMENT_FILTERS = ("doc_id", "reason")  # 찾아지는지로 문서가 있는지 알게 되는 조건


def reads_details(who: Reader) -> bool:
    """감사의 상세를 그대로 받는 사람: 관리 목록에서 모든 문서를 지나가거나(시스템 관리자 · 전사 관리자, 19차 83줄) A급까지 모든 문서를 봄."""
    return passes_unseen(Gate.RECORD, who) or who.view.everything


async def _shown_detail(row, viewer: Viewer, redactor: AuditRedactor) -> dict:
    """목록과 CSV 가 같이 쓰는 상세. 상세 권한이 없으면 최소 키만, 있으면 열람 불가 주인의 내용 글만 가림."""
    detail = json.loads(row["detail_json"])
    if not viewer.details:
        return {name: detail[name] for name in SHOWN_TO_ALL if isinstance(detail.get(name), str)} | {"detail_hidden": True}
    return await redactor.redact(row["action"], detail)


def _check_filters(query: AuditExportQuery, viewer: Viewer) -> None:
    if asked := [] if viewer.details else [name for name in DOCUMENT_FILTERS if getattr(query, name) is not None]:
        raise ApiError(403, "ROLE_REQUIRED", "문서 번호나 거부 까닭으로 찾는 것은 모든 문서를 볼 수 있는 사람만 할 수 있습니다.", {"field": asked[0]})


def outside_field(kept: tuple[datetime, datetime] | None, ranges: list[tuple[datetime, datetime]],
                  window: tuple[datetime, datetime], now: datetime) -> str | None:
    """`window = [start, end)` 가 PG 보관 범위 안(하한은 `ranges` 의 가장 이른 하한)이고 붙은 정규 파티션
    `ranges` 에 빈틈없이 덮이며 한국 날짜 오늘의 끝을 넘지 않는지. 아니면 422 의 `error.field`(시작이 밖이면 `from`, 그 밖은
    `to`). 앱은 "최근 몇 분기" 숫자를 갖지 않음(정책 설정화 계획 1.4 "보이는 범위 = 실제 PG 보관"). 가운데 빈 분기를 빈 결과로
    보이지 않음(그 기간에 기록이 없다로 읽힘). DEFAULT 파티션으로 보관 분기를 추정하지 않음."""
    start, end = window
    reach = start
    for lo, hi in sorted(ranges):
        if lo > reach:
            break
        reach = max(reach, hi)
    if reach == start or start < kept[0]:  # kept 가 None 이면 붙은 파티션이 없어 reach == start 에서 끝남
        return "from"
    today = now.astimezone(KST).date()
    if end > kst_date_range(today, today)[1] or reach < end:
        return "to"
    return None


async def _check_period(conn, start: datetime, end: datetime) -> None:
    ranges = await partition_ranges(conn, "auth_audit_log")  # 카탈로그 한 번: 하한 · 상한도 같은 결과에서(두 번 읽는 사이의 경합 없음)
    kept = (min(lo for lo, _ in ranges), max(hi for _, hi in ranges)) if ranges else None
    if field := outside_field(kept, ranges, (start, end), datetime.now(KST)):
        raise ApiError(422, "VALIDATION_FAILED", f"{field}: PG 에 보관된 기간 밖의 날짜입니다.", {"field": field})


@asynccontextmanager
async def _audited(pool, query: AuditExportQuery, viewer: Viewer, export: bool) -> AsyncIterator[tuple]:
    """기간 확인 → `audit_log_view` → 본문(호출자)을 한 트랜잭션에서. 연결과 조회 조건(이번 감사 행 제외, `size` 는 호출자)을 넘김."""
    _check_filters(query, viewer)
    start, end = query.window(viewer.max_days)
    detail = {**query.conditions(), "trace_id": viewer.trace_id, **({"export": True} if export else {})}
    try:
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
            await _check_period(conn, start, end)
            own = await record(conn, "audit_log_view", viewer.user_id, None, detail, viewer.ip)
            yield conn, LogQuery(start, end, query.filters(), own, 0)
    except asyncpg.PostgresError as exc:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "감사 조회를 처리하지 못해 결과를 내지 않았습니다. 잠시 뒤 다시 시도해 주세요.") from exc


def _item(row, detail: dict) -> AuditLogItem:
    actor = None if row["actor_user_id"] is None else AuditActor(
        user_id=row["actor_user_id"], name=row["actor_name"], dept_code=row["actor_dept"], role=row["actor_role"])
    return AuditLogItem(log_id=row["log_id"], created_at=row["created_at"].astimezone(KST), action=row["action"],
                        actor=actor, target_user_id=row["target_user_id"], ip_address=row["ip_address"],
                        detail=detail)


async def list_logs(pool, query: AuditLogQuery, viewer: Viewer) -> AuditLogListResponse:
    after = query.cursor_key(*query.window(viewer.max_days))
    async with _audited(pool, query, viewer, export=False) as (conn, scope):
        rows = await fetch_logs(conn, replace(scope, size=query.limit + 1, after=after))
        page = rows[:query.limit]
        redactor = AuditRedactor(conn, viewer.who)
        items = [_item(row, await _shown_detail(row, viewer, redactor)) for row in page]
    next_cursor = audit_cursor(page[-1]["created_at"], page[-1]["log_id"]) if len(rows) > len(page) else None
    return AuditLogListResponse(logs=items, next_cursor=next_cursor, trace_id=viewer.trace_id)


async def _csv_rows(cursor, viewer: Viewer, redactor: AuditRedactor):
    async for row in cursor:
        detail = await _shown_detail(row, viewer, redactor)
        yield (row["created_at"].astimezone(KST).isoformat(), row["action"], row["actor_user_id"], row["actor_name"],
               row["actor_dept"], row["target_user_id"], row["ip_address"], json.dumps(detail, ensure_ascii=False))


async def export_logs(pool, query: AuditExportQuery, viewer: Viewer, max_rows: int) -> CsvResponse:
    """상한 + 1 행이면 감사까지 되돌리고 422. 파일은 커밋이 확인된 뒤에만 응답으로 넘기고, 실패하면 닫음."""
    file = None
    try:
        async with _audited(pool, query, viewer, export=True) as (conn, scope):
            cursor = iter_logs(conn, replace(scope, size=max_rows + 1))
            file = await write_csv(EXPORT_COLUMNS, _csv_rows(cursor, viewer, AuditRedactor(conn, viewer.who)), max_rows)
    except RowLimitExceeded:
        raise ApiError(422, "VALIDATION_FAILED", f"to: 한 번에 {max_rows}행까지 내려받습니다. 기간 · 조건을 좁혀 주세요.",
                       {"field": "to"}) from None
    except BaseException:
        if file is not None:
            file.close()
        raise
    return CsvResponse(file, export_filename(query.from_, query.to))
