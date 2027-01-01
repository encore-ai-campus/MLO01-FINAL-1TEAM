"""새벽 작업 둘. `purge_lineage_lake`: 답변 기록의 몫만, 회사가 정한 날까지만 레이크에 둠. `compact_lineage_lake`: 문서 이력의 작은 파일을 날짜마다 하나로."""
import asyncio
import io
import json
from datetime import timedelta

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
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


def _put_rows(s3, bucket, name, *numbers) -> None:
    body = io.BytesIO()
    pq.write_table(pa.table({"lsn": pa.array(numbers, pa.int64())}), body)
    s3.put_object(Bucket=bucket, Key=name, Body=body.getvalue())


def _rows(s3, bucket, folder) -> list[int]:
    """조회가 보는 것: 지금 있는 객체의 줄."""
    found = s3.list_objects_v2(Bucket=bucket, Prefix=folder).get("Contents", ())
    return sorted(n for item in found for n in pq.read_table(io.BytesIO(s3.get_object(Bucket=bucket, Key=item["Key"])["Body"].read()))["lsn"].to_pylist())


@pytest.mark.parametrize("versioning", ["Enabled", "Suspended"])
def test_small_files_become_one_and_no_old_version_comes_back(monkeypatch, capsys, versioning):
    day, today, answers = _name("document_version", 1, ""), _name("document_version", 0, ""), _name("answer_run", 1, "")

    async def go(s3, bucket):
        async with isolated_db() as db:
            call = caller(db, monkeypatch, capsys)
            assert await call("compact_lineage_lake") == (jobs.OK, 0, 0)  # 버킷을 정하지 않은 회사
            monkeypatch.setenv("LINEAGE_LAKE_BUCKET", bucket)
            monkeypatch.setenv("RAW_BUCKET", bucket)
            assert await call("compact_lineage_lake") == (jobs.MISCONFIGURED, 0, 0)
            monkeypatch.setenv("RAW_BUCKET", "raw")
            for folder in (day, today, answers):
                _put_rows(s3, bucket, folder + "part-a", 1, 2)
                _put_rows(s3, bucket, folder + "part-b", 3)
            _put_rows(s3, bucket, day + "part-b", 4)  # 덮어쓴 지난 판은 지금의 줄이 아님
            _put_rows(s3, bucket, day + "part-gone", 9)
            s3.delete_object(Bucket=bucket, Key=day + "part-gone")  # 판을 남기는 버킷에서는 지운 표시만 붙음
            assert await call("compact_lineage_lake") == (jobs.OK, 1, 0)
            assert _rows(s3, bucket, day) == [1, 2, 4] and _rows(s3, bucket, today) == _rows(s3, bucket, answers) == [1, 2, 3]
            [merged] = [name for name in _left(s3, bucket) if name.startswith(day) and not name.endswith("part-gone")]
            assert merged.startswith(day + "merged-")
            assert await call("compact_lineage_lake") == (jobs.OK, 0, 0)
            s3.put_object(Bucket=bucket, Key=day + "part-c", Body=b"broken")
            _put_rows(s3, bucket, day + "part-d", 5)
            assert await call("compact_lineage_lake") == (jobs.FAILED, 0, 1) and merged in _left(s3, bucket)

    with rustfs() as fixture:
        s3, bucket = fixture
        s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": versioning})
        monkeypatch.setenv("S3_ENDPOINT_URL", s3.meta.endpoint_url)
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        asyncio.run(go(s3, bucket))
