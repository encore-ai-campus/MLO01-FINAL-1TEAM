"""분기마다 나눈 표의 고르기와 견주기: 감사 · 신고 표에서 보관 분기를 넘은 파티션, 그 줄을 읽어 Parquet 에 쓰거나 세기. 저장소는 모름.

분기는 한국 시각(증분 20261228_01). 넘었는지는 떼는 함수 `fn_detach_archived_partition` 과 같은 식으로 DB 가 판정함.
"""
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import get_args

from rag_pipeline.jobs import JobConfigError
from rag_pipeline.parquet_file import BATCH_ROWS, Content, ContentCounter, ParquetWriter
from rag_shared.audit import LINEAGE_TABLE, RETENTION_TABLES, named_partitions
from rag_shared.current_version import KST, quarter
from rag_shared.policy_settings.feedback_policy import FeedbackPolicy, FeedbackState

log = logging.getLogger(__name__)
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
DETACH_LOCK_TIMEOUT = "3s"  # 떼려고 기다리는 동안 뒤에 온 로그인 · 답변의 감사도 줄을 서므로 짧게 물러남
FROZEN_TIMEOUT = "3s"  # 뗀 뒤 커밋하기 전에 이 프로세스가 멈추면 DB 가 되돌리고 잠금을 풂
PROOF_SQL = """
INSERT INTO pipeline_checkpoint AS p (pipeline_name, metadata_json) VALUES ($1, $2::jsonb)
ON CONFLICT (pipeline_name) DO UPDATE SET metadata_json = p.metadata_json || EXCLUDED.metadata_json, last_processed_at = now()
"""
KEEP_FROM_SQL = """
SELECT (date_trunc('quarter', NOW() AT TIME ZONE 'Asia/Seoul') - make_interval(months => $1 * 3)) AT TIME ZONE 'Asia/Seoul'
"""
COLUMNS_SQL = """
SELECT attname AS name, pg_catalog.format_type(atttypid, NULL) AS type FROM pg_catalog.pg_attribute
WHERE attrelid = pg_catalog.to_regclass($1) AND attnum > 0 AND NOT attisdropped ORDER BY attnum
"""


# 떨어져 있는 분기 표마다: 확인하고 뗀 것인지, 뗀 지 7일(16차 266줄의 예)이 넘었는지
LEFT_SQL = """
SELECT c.relname AS name, coalesce(p.metadata_json->>'row_count_verified' = 'true' AND p.metadata_json->>'detached_at' IS NOT NULL, false) AS checked,
       (p.metadata_json->>'detached_at')::timestamptz < now() - interval '7 days' AS old
FROM pg_catalog.pg_class c LEFT JOIN pipeline_checkpoint p ON p.pipeline_name = $2 || c.relname
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND NOT c.relispartition
  AND c.relname ~ ('^(' || array_to_string($1::text[], '|') || ')_[0-9]{4}_q[1-4]$') ORDER BY 1
"""


@dataclass(frozen=True)
class Detachable:
    """떼는 작업 하나가 맡은 표와, 떼는 함수가 보는 확인 기록의 이름."""
    tables: tuple[str, ...]
    checkpoint: str
    at_column: str
    detach: str  # 떼는 함수. 인자는 `takes`
    takes: tuple[str, ...]  # `Quarter` 의 칸


ARCHIVED = Detachable(RETENTION_TABLES, "parquet_archive_", "created_at", "fn_detach_archived_partition($1, $2)", ("table", "name"))
LINEAGE = Detachable((LINEAGE_TABLE,), "lineage_archive_", "occurred_at", "fn_detach_doc_lineage_partition($1)", ("name",))


@dataclass(frozen=True)
class Quarter:
    table: str
    name: str  # YYYY_qN. DB 함수가 받는 이름
    lo: datetime
    hi: datetime

    @property
    def partition(self) -> str:
        return f"{self.table}_{self.name}"


def quarter_at(table: str, at: datetime) -> Quarter:
    """그 시각이 든 분기."""
    name = quarter(at).replace("-Q", "_q")
    year, number = int(name[:4]), int(name[-1])
    return Quarter(table, name, datetime(year, number * 3 - 2, 1, tzinfo=KST), datetime(year + number // 4, number % 4 * 3 + 1, 1, tzinfo=KST))


def name_quarter(table: str, partition: str, lo: datetime, hi: datetime) -> Quarter:
    """떼는 함수는 이름으로 떼므로, 이름과 구간이 어긋난 파티션은 읽은 것과 다른 것을 떼게 됨."""
    found = quarter_at(table, lo)
    if (partition, lo, hi) != (found.partition, found.lo, found.hi):
        raise JobConfigError(f"파티션 {partition} 의 구간이 이름의 분기(한국 시각)와 다릅니다. 증분 20261228_01 을 먼저 넣습니다")
    return found


async def read_quarters(conn, table: str) -> list[Quarter]:
    """지금 붙어 있는 정규 파티션, 오래된 것부터."""
    return [name_quarter(table, *row) for row in await named_partitions(conn, table)]


async def keep_from(conn, quarters: int) -> datetime:
    """이 시각부터는 DB 에 둠."""
    return await conn.fetchval(KEEP_FROM_SQL, quarters)


async def stray_rows(conn, table: str, before: datetime, since: datetime | None = None) -> int:
    """제 분기가 아니라 기본 파티션에 있는 줄. 정상이면 0."""
    at = owner_of(table).at_column
    return await conn.fetchval(f"SELECT count(*) FROM public.{table}_default WHERE {at} < $1 AND ($2::timestamptz IS NULL OR {at} >= $2)", before, since)


async def report_left(conn, mine: Detachable, before: datetime, tally) -> None:
    """뗄 수 없는 줄과, 떼고 남은 표를 알림."""
    for table in mine.tables:
        if rows := await stray_rows(conn, table, before):
            tally.failed += 1
            log.error("보관 분기를 넘은 %d줄이 %s_default 에 있어 옮기지 못함", rows, table, extra={"event": "archive.stray_rows"})
    left = await conn.fetch(LEFT_SQL, list(mine.tables), mine.checkpoint)
    if old := [row["name"] for row in left if row["checked"] and row["old"]]:
        log.warning("뗀 지 7일이 넘은 표가 남아 있음(DBA 가 지움): %s", ", ".join(old), extra={"event": "archive.detached_left"})
    if unchecked := [row["name"] for row in left if not row["checked"]]:
        tally.failed += len(unchecked)
        log.error("이 작업이 확인하고 뗀 것이 아닌 표가 있음. 장기 보관 파일이 없을 수 있으니 지우지 말 것: %s", ", ".join(unchecked),
                  extra={"event": "archive.unchecked_left"})


def owner_of(table: str) -> Detachable:
    return LINEAGE if table in LINEAGE.tables else ARCHIVED


async def detach(conn, found: Quarter, check: Callable[[], Awaitable[None]], proof: Mapping[str, object]) -> None:
    """확인한 분기를 뗌. `check` 는 그 뒤에 줄이 바뀌지 못하게 잠그고 다시 견줌(다르면 오류). 떼는 함수는 확인 기록이 있는 것만 떼므로 `proof` 를 먼저 적음."""
    mine = owner_of(found.table)
    async with conn.transaction():
        await conn.execute(f"SET LOCAL lock_timeout = '{DETACH_LOCK_TIMEOUT}'")
        await check()
        await conn.execute(PROOF_SQL, mine.checkpoint + found.partition, json.dumps({**proof, "detached_at": datetime.now(KST).isoformat()}))
        await conn.execute(f"SET LOCAL idle_in_transaction_session_timeout = '{FROZEN_TIMEOUT}'")
        await conn.fetchval(f"SELECT {mine.detach}", *(getattr(found, name) for name in mine.takes))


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


async def read_batches(conn, found: Quarter) -> AsyncIterator[list]:
    """그 분기의 줄. 옮긴 파일(`parquet_file.read_rows`)과 같은 칸 · 같은 꼴. 트랜잭션 안에서만 부름."""
    async for rows in _batches(conn, found, await _columns(conn, found)):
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
