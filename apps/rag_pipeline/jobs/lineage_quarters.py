"""문서 이력(`doc_lineage_event`)의 지난 분기를 운영 표에서 뗌(계정 `rag_batch`, 25차 73줄). 스트리밍이 레이크에 실은 것을 줄마다 확인한 뒤에만.

줄 수가 아니라 번호로 봄: 레이크에는 같은 줄이 두 번 있을 수 있어(`rag_stream/README.md` 8절) 빠진 줄을 수로는 모름. 뗀 표를 지우는 것은 DBA.
"""
import asyncio
import logging
import tempfile
from datetime import date, timedelta
from pathlib import Path

import asyncpg

from rag_pipeline.jobs import check_or_config_error, job_config, job_setting
from rag_pipeline.jobs.lineage_lake import has_lake
from rag_pipeline.jobs.quarters import LINEAGE, Quarter, detach, keep_from, read_quarters, report_left
from rag_pipeline.parquet_file import read_column
from rag_pipeline.storage import LineageLake, StorageError, build_lineage_lake
from rag_shared.audit import LINEAGE_TABLE
from rag_shared.current_version import KST, kst_date_range

log = logging.getLogger(__name__)


class NotInTheLake(ValueError):
    """레이크에 없는 줄이 있음."""


def _lake_ids(lake: LineageLake, day: date) -> set[str]:
    with tempfile.TemporaryDirectory(prefix="rag-lineage-") as folder:  # 0700, 실패해도 지움
        paths = lake.download_day(LINEAGE_TABLE, day, Path(folder))
        return {number for path in paths for numbers in read_column(path, "pk") for number in numbers}


async def _check_day(conn, lake: LineageLake, found: Quarter, day: date) -> tuple[int, int]:
    """그날(한국)의 (DB 의 줄 수, 그 가운데 레이크에 없는 수). 레이크의 날짜 폴더도 한국 날짜."""
    rows = await conn.fetch(f"SELECT event_id::text FROM public.{found.partition} WHERE occurred_at >= $1 AND occurred_at < $2", *kst_date_range(day, day))
    if not rows:
        return 0, 0
    return len(rows), len({row[0] for row in rows} - await asyncio.to_thread(_lake_ids, lake, day))


async def _check(conn, lake: LineageLake, found: Quarter) -> int:
    """레이크에 모두 있는 것을 확인한 줄 수."""
    checked, days = [], (found.hi - found.lo).days
    for offset in range(days):
        checked.append(await _check_day(conn, lake, found, found.lo.astimezone(KST).date() + timedelta(days=offset)))
    if missing := sum(lost for _, lost in checked):
        raise NotInTheLake(f"{missing}줄이 레이크에 없음")
    return sum(rows for rows, _ in checked)


async def _detach(conn, found: Quarter, rows: int) -> None:
    async def unchanged() -> None:
        await conn.execute(f"LOCK TABLE public.{found.partition} IN SHARE MODE")
        if await conn.fetchval(f"SELECT count(*) FROM public.{found.partition}") != rows:
            raise NotInTheLake("확인하는 사이 줄이 늘었음")
    await detach(conn, found, unchanged, {"row_count_verified": True, "rows": rows})


async def _try_detach(conn, lake: LineageLake, found: Quarter, tally) -> None:
    try:
        rows = await _check(conn, lake, found)
        await _detach(conn, found, rows)
    except NotInTheLake as e:
        tally.failed += 1
        log.error("%s 을 떼지 않음: %s", found.partition, e, extra={"event": "archive.lineage_missing"})
    except (ValueError, OSError, StorageError, asyncpg.PostgresError) as e:
        if conn.is_closed():
            raise
        tally.fail(e, f"{found.partition} 을")
    else:
        tally.done += 1
        log.info("%s 의 %d줄이 레이크에 있는 것을 확인하고 뗌", found.partition, rows, extra={"event": "archive.quarter_moved"})


async def detach_lineage_quarters(conn, tally) -> None:
    """DB 에 두는 분기는 감사 · 신고와 같은 회사 설정(04ERD_v2.5 428줄 "1년 경과 감사·리니지 파티션 정리"). 레이크를 쓰지 않는 회사는 확인할 곳이 없어 떼지 않음."""
    if not has_lake():
        return
    before = await keep_from(conn, (await job_setting(conn, "retention_policy")).audit_db_keep_quarters)
    await report_left(conn, LINEAGE, before, tally)
    if not (due := [found for found in await read_quarters(conn, LINEAGE_TABLE) if found.lo < before]):
        return
    lake = build_lineage_lake(job_config())
    try:
        await check_or_config_error(lake)
        for found in due:
            await _try_detach(conn, lake, found, tally)
    finally:
        lake.close()
