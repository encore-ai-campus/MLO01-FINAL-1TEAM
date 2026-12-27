"""분기 이관의 고르기와 견주기: 감사 · 신고 표에서 보관 분기를 넘은 파티션, 그 줄을 읽어 Parquet 에 쓰거나 세기. 저장소는 모름.

분기는 한국 시각(증분 20261228_01). 넘었는지는 떼는 함수 `fn_detach_archived_partition` 과 같은 식으로 DB 가 판정함.
"""
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import get_args

from rag_pipeline.jobs import JobConfigError
from rag_pipeline.parquet_file import BATCH_ROWS, Content, ContentCounter, ParquetWriter
from rag_shared.audit import named_partitions
from rag_shared.current_version import KST, quarter
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy, FeedbackState

ROW_ID = {"auth_audit_log": "log_id", "answer_feedback": "feedback_id"}  # 기본 키에서 시각을 뺀 칸
# DB 의 형 → (Parquet 의 형, 읽을 때 바꿀 형). 모르는 형의 칸이 생기면 빠뜨리지 않고 멈춤
KINDS = {
    "uuid": ("text", "text"),
    "text": ("text", "text"),
    "character varying": ("text", "text"),
    "jsonb": ("text", "text"),
    "boolean": ("bool", "boolean"),
    "smallint": ("int", "bigint"),
    "integer": ("int", "bigint"),
    "bigint": ("int", "bigint"),
    "timestamp with time zone": ("time", "timestamptz"),
    "uuid[]": ("texts", "text[]"),
    "text[]": ("texts", "text[]"),
    "character varying[]": ("texts", "text[]"),
}
KEEP_FROM_SQL = """
SELECT (date_trunc('quarter', NOW() AT TIME ZONE 'Asia/Seoul') - make_interval(months => $1 * 3)) AT TIME ZONE 'Asia/Seoul'
"""
COLUMNS_SQL = """
SELECT attname AS name, pg_catalog.format_type(atttypid, NULL) AS type FROM pg_catalog.pg_attribute
WHERE attrelid = pg_catalog.to_regclass($1) AND attnum > 0 AND NOT attisdropped ORDER BY attnum
"""


@dataclass(frozen=True)
class Quarter:
    table: str
    name: str  # YYYY_qN. DB 함수가 받는 이름
    lo: datetime
    hi: datetime

    @property
    def partition(self) -> str:
        return f"{self.table}_{self.name}"


def name_quarter(table: str, partition: str, lo: datetime, hi: datetime) -> Quarter:
    """떼는 함수는 이름으로 떼므로, 이름과 구간이 어긋난 파티션은 읽은 것과 다른 것을 떼게 됨."""
    found = Quarter(table, quarter(lo).replace("-Q", "_q"), lo, hi)
    year, number = int(found.name[:4]), int(found.name[-1])
    start = datetime(year, number * 3 - 2, 1, tzinfo=KST)
    end = datetime(year + number // 4, number % 4 * 3 + 1, 1, tzinfo=KST)
    if (partition, lo, hi) != (found.partition, start, end):
        raise JobConfigError(f"파티션 {partition} 의 구간이 이름의 분기(한국 시각)와 다릅니다. 증분 20261228_01 을 먼저 넣습니다")
    return found


async def read_quarters(conn, table: str) -> list[Quarter]:
    """지금 붙어 있는 정규 파티션, 오래된 것부터."""
    return [name_quarter(table, *row) for row in await named_partitions(conn, table)]


async def keep_from(conn, quarters: int) -> datetime:
    """이 시각부터는 DB 에 둠."""
    return await conn.fetchval(KEEP_FROM_SQL, quarters)


async def stray_rows(conn, table: str, before: datetime) -> int:
    """보관 분기를 넘었는데 기본 파티션에 있어 옮길 수 없는 줄. 정상이면 0."""
    return await conn.fetchval(f"SELECT count(*) FROM public.{table}_default WHERE created_at < $1", before)


async def unfinished_feedback(conn, found: Quarter, policy: FeedbackPolicy) -> int:
    """아직 처리할 수 있는 신고. 좋아요는 처리 대상이 아니라 상태가 처음 그대로 남음."""
    waiting = [state for state in get_args(FeedbackState) if policy.unhandled(state)]
    return await conn.fetchval(f"SELECT count(*) FROM public.{found.partition} WHERE feedback_type <> 'like' AND review_status = ANY($1::text[])", waiting)


async def golden_candidates(conn, found: Quarter) -> int:
    return await conn.fetchval(f"SELECT count(*) FROM public.{found.partition} WHERE is_golden_candidate")


async def _columns(conn, found: Quarter) -> dict[str, tuple[str, str]]:
    rows = await conn.fetch(COLUMNS_SQL, f"public.{found.partition}")
    unknown = [row["name"] for row in rows if row["type"] not in KINDS]
    if unknown:
        raise JobConfigError(f"{found.table} 의 칸 {', '.join(unknown)} 을 Parquet 으로 옮기는 법이 없습니다")
    return {row["name"]: KINDS[row["type"]] for row in rows}


async def _batches(conn, found: Quarter, columns: dict[str, tuple[str, str]]) -> AsyncIterator[list]:
    """트랜잭션 안에서만 부름. 차례가 늘 같아야 내용 해시를 견줄 수 있음."""
    picked = ", ".join(f'"{name}"::{cast} AS "{name}"' for name, (_, cast) in columns.items())
    source = f"public.{found.partition} AS p"
    cursor = await conn.cursor(f"SELECT {picked} FROM {source} ORDER BY p.created_at, p.{ROW_ID[found.table]}")
    while rows := await cursor.fetch(BATCH_ROWS):
        yield rows


async def _copy(batches: AsyncIterator[list], out: ParquetWriter) -> Content:
    with out:
        async for rows in batches:
            out.write(rows)
    return out.content


async def write_quarter(conn, found: Quarter, path: Path) -> Content:
    """한 시점의 모든 칸 · 모든 줄. 신고를 고치는 사람을 막지 않게 잠그지 않음: 그 사이 바뀐 것은 떼기 앞의 `count_quarter` 가 찾음."""
    metadata = {"table": found.table, "quarter": found.name, "from": found.lo.astimezone(KST).isoformat(), "to": found.hi.astimezone(KST).isoformat()}
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        columns = await _columns(conn, found)
        out = ParquetWriter(path, {name: kind for name, (kind, _) in columns.items()}, metadata)
        return await _copy(_batches(conn, found, columns), out)


async def count_quarter(conn, found: Quarter) -> Content:
    """떼는 트랜잭션 안에서 고칠 수 없게 잠그고(읽기는 됨) 셈."""
    await conn.execute(f"LOCK TABLE public.{found.partition} IN SHARE MODE")
    counter = ContentCounter()
    async for rows in _batches(conn, found, await _columns(conn, found)):
        counter.add(rows)
    return counter.content
