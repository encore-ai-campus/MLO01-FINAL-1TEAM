"""분기 이관 시험의 공용 도우미: 지난 분기의 파티션과 줄을 만듦."""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from rag_shared.audit import RETENTION_TABLES
from rag_shared.current_version import KST

UTC_NAME, SEOUL_NAME = "UTC", "Asia/Seoul"
ZONES = {UTC_NAME: timezone.utc, SEOUL_NAME: KST}
OWNER = "rag_db_migrator"
SET_POLICY = """INSERT INTO system_setting (setting_key, setting_value) VALUES ($1, $2::jsonb)
ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, version = system_setting.version + 1"""


def start_of(index: int, zone: str = SEOUL_NAME) -> datetime:
    """`index` = 해 × 4 + (분기 − 1)."""
    return datetime(index // 4, index % 4 * 3 + 1, 1, tzinfo=ZONES[zone])


def index_of(at: datetime, zone: str = SEOUL_NAME) -> int:
    at = at.astimezone(ZONES[zone])
    return at.year * 4 + (at.month - 1) // 3


def name_of(index: int) -> str:
    return f"{index // 4}_q{index % 4 + 1}"


async def set_policy(owner, key: str, value: dict) -> None:
    await owner.execute(SET_POLICY, key, json.dumps(value))


async def keep_quarters(owner, keep: int) -> None:
    await set_policy(owner, "retention_policy", {"chunk_keep_versions": 5, "chunk_keep_years": 3, "audit_db_keep_quarters": keep,
                                                 "job_result_keep_days": 90})


async def add_partition(owner, table: str, name: str, lo: datetime, hi: datetime) -> None:
    await owner.execute(f"CREATE TABLE public.{table}_{name} PARTITION OF public.{table} FOR VALUES FROM ('{lo.isoformat()}') TO ('{hi.isoformat()}');"
                        f"ALTER TABLE public.{table}_{name} OWNER TO {OWNER};"
                        f"GRANT SELECT, MAINTAIN ON public.{table}_{name} TO rag_batch")


async def rebuild_partitions(owner, first: int, last: int, zone: str = SEOUL_NAME) -> None:
    """붙어 있던 정규 파티션을 지우고 `first` ~ `last` 분기를 `zone` 의 경계로 다시 만듦. 표의 주인은 서버처럼 이관 역할."""
    for table in RETENTION_TABLES:
        for row in await owner.fetch("SELECT inhrelid::regclass::text AS name FROM pg_inherits WHERE inhparent = $1::regclass", f"public.{table}"):
            await owner.execute(f"ALTER TABLE {row['name']} OWNER TO {OWNER}" if row["name"].endswith("_default") else f"DROP TABLE {row['name']}")
        await owner.execute(f"ALTER TABLE public.{table} OWNER TO {OWNER}")
        for index in range(first, last + 1):
            await add_partition(owner, table, name_of(index), start_of(index, zone), start_of(index + 1, zone))


async def change_functions(owner, *pairs: tuple[str, str]) -> None:
    """떼는 함수의 글을 바꿈: 고정한 시각 흉내."""
    text = await owner.fetchval("SELECT pg_get_functiondef('public.fn_detach_archived_partition(text, text)'::regprocedure)")
    for before, after in pairs:
        assert before in text
        text = text.replace(before, after)
    await owner.execute(text)


async def add_audit(owner, at: datetime, count: int = 1, detail: dict | None = None) -> None:
    await owner.executemany("INSERT INTO auth_audit_log (action, detail_json, ip_address, created_at) VALUES ('doc_view', $1::jsonb, $2, $3)",
                            [(json.dumps(detail or {"글": "가\n나", "n": i}, ensure_ascii=False), None if i % 2 else "10.0.0.1", at + timedelta(seconds=i))
                             for i in range(count)])


async def add_feedback(owner, at: datetime, kind: str = "error_report", status: str = "resolved"):
    return await owner.fetchval(
        "INSERT INTO answer_feedback (query_text, answer_snapshot, cited_chunk_ids, cited_version_ids, feedback_type, review_status, created_at)"
        " VALUES ('질문', NULL, ARRAY['조각 1', NULL, ''], $1, $2, $3, $4) RETURNING feedback_id", [uuid4()], kind, status, at)
