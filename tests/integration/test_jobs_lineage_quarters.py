"""새벽 작업 `detach_lineage_quarters`: 문서 이력의 지난 분기는 줄마다 레이크에 있는 것을 확인한 뒤에만 떨어짐. 실제 `rag_batch` 계정과 저장소."""
import asyncio
import io
import json
import logging
from datetime import datetime, timedelta

import asyncpg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from jobs_common import caller
from quarters_common import add_partition, index_of, name_of, start_of
from test_api_rate_limits import isolated_db
from test_ingest_reservation_recovery import rustfs

from rag_pipeline.jobs import __main__ as jobs
from rag_shared.current_version import KST
from rag_shared.policy_settings import DEFAULTS

NOW = index_of(datetime.now(KST))
OLD, KEPT = NOW - 5, NOW - 4  # 기본 네 분기보다 앞은 하나
TABLE = "doc_lineage_event"
PART = f"{TABLE}_{name_of(OLD)}"
ATTACHED = "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = 'doc_lineage_event'::regclass AND inhrelid::regclass::text !~ '_default$' ORDER BY 1"


async def add(owner, at) -> tuple[str, datetime]:
    return await owner.fetchval("INSERT INTO doc_lineage_event (doc_lineage_key, stage, outcome, metrics_json, occurred_at) VALUES ('T-PUB', 'retagged', 'ok', '{}', $1)"
                                " RETURNING event_id::text", at), at


@pytest.fixture
def scenario(monkeypatch, capsys):
    """`scenario(async (owner, call, put, rows, db))`. 지난 분기에 줄 셋(첫날 0시 · 둘째 날 · 마지막 날 23시 59분), 그다음 분기에 하나."""
    def run(work):
        async def go(s3, bucket):
            def put(rows, name="part-0", *, day=None):
                folders = {}
                for number, at in rows:
                    folders.setdefault(day or at.astimezone(KST).date(), []).append(number)
                for date, numbers in folders.items():
                    body = io.BytesIO()
                    pq.write_table(pa.table({"pk": numbers, "lsn": pa.array(range(len(numbers)), pa.int64())}), body)
                    s3.put_object(Bucket=bucket, Key=f"events/source_table={TABLE}/event_date={date}/{name}", Body=body.getvalue())
            monkeypatch.setenv("LINEAGE_LAKE_BUCKET", bucket)
            async with isolated_db() as db:
                for row in await db.owner.fetch(ATTACHED):
                    await db.owner.execute(f"DROP TABLE {row[0]}")
                for index in range(OLD, NOW + 3):
                    await add_partition(db.owner, TABLE, name_of(index), start_of(index), start_of(index + 1))
                rows = [await add(db.owner, at) for at in (start_of(OLD), start_of(OLD) + timedelta(days=1), start_of(KEPT) - timedelta(minutes=1))]
                await add(db.owner, start_of(KEPT))
                await work(db.owner, caller(db, monkeypatch, capsys), put, rows, db)

        with rustfs() as (s3, bucket):
            monkeypatch.setenv("S3_ENDPOINT_URL", s3.meta.endpoint_url)
            monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
            monkeypatch.setenv("RAW_BUCKET", "raw")
            asyncio.run(go(s3, bucket))
    return run


async def attached(owner) -> list[str]:
    return [row[0].removeprefix(f"{TABLE}_") for row in await owner.fetch(ATTACHED)]

ALL = [name_of(index) for index in range(OLD, NOW + 3)]


def test_only_the_quarter_whose_every_row_is_in_the_lake_is_detached(scenario, caplog):
    async def work(owner, call, put, rows, db):
        put(rows[:2])
        put(rows[2:], day=start_of(KEPT).date())  # 다른 날의 폴더에 있는 것은 그날의 것이 아님
        put([rows[0], rows[0]], "part-1")  # 같은 줄이 두 번: 수로 세면 셋이 되어 맞는 것처럼 보임
        with caplog.at_level(logging.INFO):
            assert await call("detach_lineage_quarters") == (jobs.FAILED, 0, 1)
        assert f"{PART} 을 떼지 않음: 1줄이 레이크에 없음" in caplog.text and rows[2][0] not in caplog.text
        assert await attached(owner) == ALL and not await owner.fetchval("SELECT count(*) FROM pipeline_checkpoint WHERE pipeline_name LIKE 'lineage_archive_%'")
        put(rows[2:], ".part-being-written")  # 스트리밍이 쓰는 중인 파일은 아직 줄이 아님
        assert await call("detach_lineage_quarters") == (jobs.FAILED, 0, 1)
        put(rows[2:], "part-2")
        assert await call("detach_lineage_quarters") == (jobs.OK, 1, 0)
        assert await attached(owner) == ALL[1:]
        assert await owner.fetchval(f"SELECT count(*) FROM {PART}") == 3  # 뗀 표는 DBA 가 지울 때까지 남음
        proof = await owner.fetchrow("SELECT metadata_json->>'row_count_verified' AS ok, (metadata_json->>'rows')::int AS rows FROM pipeline_checkpoint WHERE pipeline_name = $1", f"lineage_archive_{PART}")
        assert tuple(proof) == ("true", 3)
        assert await call("detach_lineage_quarters") == (jobs.OK, 0, 0)
    scenario(work)


def test_a_row_written_after_the_check_keeps_the_quarter(scenario, monkeypatch):
    from rag_pipeline.jobs import lineage_quarters

    async def work(owner, call, put, rows, db):
        put(rows)
        real = lineage_quarters._detach

        async def late(conn, found, count):
            other = await asyncpg.connect(db.root._replace(path=f"/{db.name}").geturl())  # 작업은 다른 이벤트 루프에서 돎
            await add(other, start_of(OLD) + timedelta(days=5))
            await other.close()
            await real(conn, found, count)
        with monkeypatch.context() as patch:
            patch.setattr(lineage_quarters, "_detach", late)
            assert await call("detach_lineage_quarters") == (jobs.FAILED, 0, 1)
        assert await attached(owner) == ALL
    scenario(work)


def test_a_busy_table_is_left_for_the_next_night(scenario):
    async def work(owner, call, put, rows, db):
        put(rows)
        async with owner.transaction():
            await owner.execute(f"LOCK TABLE {PART} IN ROW EXCLUSIVE MODE")
            assert await call("detach_lineage_quarters") == (jobs.FAILED, 0, 1)
        assert await call("detach_lineage_quarters") == (jobs.OK, 1, 0)
    scenario(work)


def test_rows_out_of_place_and_tables_left_behind_are_told_like_the_audit(scenario, caplog):
    async def work(owner, call, put, rows, db):
        put(rows)
        await add(owner, start_of(OLD - 1))  # 칸이 없는 분기라 기본 칸으로
        assert await call("detach_lineage_quarters") == (jobs.FAILED, 1, 1)
        assert f"보관 분기를 넘은 1줄이 {TABLE}_default 에 있어" in caplog.text and "7일" not in caplog.text
        await owner.execute(f"DELETE FROM {TABLE}_default")
        await owner.execute("UPDATE pipeline_checkpoint SET metadata_json = metadata_json || jsonb_build_object('detached_at', now() - interval '8 days') WHERE pipeline_name = $1", f"lineage_archive_{PART}")
        assert await call("detach_lineage_quarters") == (jobs.OK, 0, 0)
        assert f"뗀 지 7일이 넘은 표가 남아 있음(DBA 가 지움): {PART}" in caplog.text
        await owner.execute(f"ALTER TABLE {TABLE} DETACH PARTITION {TABLE}_{name_of(KEPT)}")  # 확인 없이 손으로 뗌
        assert await call("detach_lineage_quarters") == (jobs.FAILED, 0, 1) and f"지우지 말 것: {TABLE}_{name_of(KEPT)}" in caplog.text
        assert await call("archive_quarters") == (jobs.OK, 0, 0)  # 감사의 작업은 이력의 표를 세지 않음
    scenario(work)


def test_the_company_decides_how_many_quarters_stay(scenario):
    """감사 · 신고와 같은 설정. 재시작 없이 다음 실행부터."""
    async def work(owner, call, put, rows, db):
        async def keep(quarters):
            value = {**DEFAULTS["retention_policy"].model_dump(mode="json"), "audit_db_keep_quarters": quarters}
            await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('retention_policy', $1::jsonb) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value))
        put(rows)
        await keep(5)
        assert await call("detach_lineage_quarters") == (jobs.OK, 0, 0) and await attached(owner) == ALL
        await keep(4)
        assert await call("detach_lineage_quarters") == (jobs.OK, 1, 0) and await attached(owner) == ALL[1:]
    scenario(work)


def test_a_company_without_a_lake_keeps_every_quarter(scenario, monkeypatch):
    async def work(owner, call, put, rows, db):
        monkeypatch.delenv("LINEAGE_LAKE_BUCKET")
        assert await call("detach_lineage_quarters") == (jobs.OK, 0, 0) and await attached(owner) == ALL
    scenario(work)
