"""새벽 작업 `purge_lineage_lake`: 답변 기록의 몫만, 회사가 정한 날까지만 레이크에 둠."""
import asyncio
import json
from datetime import timedelta

from jobs_common import caller
from test_api_rate_limits import isolated_db
from test_ingest_reservation_recovery import rustfs

from rag_pipeline.jobs import __main__ as jobs
from rag_shared.current_version import today_kst


def _name(table, days, file="part-0.parquet"):
    return f"events/source_table={table}/event_date={today_kst() - timedelta(days=days)}/{file}"


def _left(s3, bucket) -> set[str]:
    """지난 판과 지운 표시까지."""
    page = s3.list_object_versions(Bucket=bucket)
    return {item["Key"] for kind in ("Versions", "DeleteMarkers") for item in page.get(kind, ())}


def test_only_old_answer_runs_are_deleted(monkeypatch, capsys):
    kept = {_name("answer_run", 90), _name("answer_run", 0), _name("document_version", 400), _name("auth_audit_log", 91),
            "events/source_table=answer_run/event_date=2020-01-01", "events/source_table=answer_run/other/part-0.parquet",
            "events/source_table=answer_run2/event_date=2020-01-01/part-0.parquet", "other/event_date=2020-01-01/part-0.parquet"}
    old = {_name("answer_run", 91), _name("answer_run", 200, "part-1.parquet")}

    async def go(s3, bucket):
        async with isolated_db() as db:
            call = caller(db, monkeypatch, capsys)
            assert await call("purge_lineage_lake") == (jobs.OK, 0, 0)  # 버킷을 정하지 않은 회사
            monkeypatch.setenv("LINEAGE_LAKE_BUCKET", bucket)
            monkeypatch.delenv("RAW_BUCKET", raising=False)
            assert await call("purge_lineage_lake") == (jobs.MISCONFIGURED, 0, 0)
            monkeypatch.setenv("RAW_BUCKET", bucket)  # 원본 버킷에서는 지우지 않음
            assert await call("purge_lineage_lake") == (jobs.MISCONFIGURED, 0, 0)
            monkeypatch.setenv("RAW_BUCKET", "raw")
            for name in kept | old:
                s3.put_object(Bucket=bucket, Key=name, Body=b"x")
            s3.put_object(Bucket=bucket, Key=_name("answer_run", 91), Body=b"y")  # 지난 판이 하나 더
            assert await call("purge_lineage_lake") == (jobs.OK, 3, 0) and _left(s3, bucket) == kept
            assert await call("purge_lineage_lake") == (jobs.OK, 0, 0)
            await db.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('answer_record', $1)",
                                   json.dumps({"mode": "off", "pending_hours": 24, "keep_days": 7}))
            assert await call("purge_lineage_lake") == (jobs.OK, 1, 0) and _left(s3, bucket) == kept - {_name("answer_run", 90)}

    with rustfs() as fixture:
        s3, bucket = fixture
        monkeypatch.setenv("S3_ENDPOINT_URL", s3.meta.endpoint_url)
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        asyncio.run(go(s3, bucket))
