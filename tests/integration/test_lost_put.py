"""저장을 시작했지만 S3 에 원본이 없는 예약: 10분이 지나면 포기로 닫고, 같은 문서를 다시 올릴 수 있음(16차 회신 3절 #5)."""
import asyncio
from uuid import UUID

import pytest
from test_api_rate_limits import isolated_db, role_pool
from test_ingest_reservation_recovery import job, put, receipt, reserve, rustfs, snapshot

from rag_pipeline.intake_store import PgIntake
from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.storage import OriginalStore, S3Storage
from rag_shared.errors import ApiError


def scene(fn):
    async def go(s3, bucket):
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool:
            await fn(s3, bucket, db.owner, pool, OriginalStore(S3Storage(s3, bucket)))
    with rustfs() as (s3, bucket):
        asyncio.run(go(s3, bucket))


async def started(owner, pool, j, minutes):
    async with PgIntake(pool).upload_session(j.job_id) as session:
        await reserve(session, j)
    await owner.execute("UPDATE pipeline_job SET reservation_put_started_at = clock_timestamp() - make_interval(mins => $2) WHERE job_id = $1",
                        UUID(j.job_id), minutes)


def test_a_lost_put_is_closed_after_ten_minutes_and_the_document_can_be_sent_again():
    async def go(s3, bucket, owner, pool, store):
        j, intake = job("IT-FIN-981", bucket), PgIntake(pool)
        await started(owner, pool, j, 9)
        await reconcile_reservations(pool, store)
        assert (await snapshot(owner, j))["job_status"] == "reserved"
        with pytest.raises(ApiError) as busy:
            async with intake.upload_session(j.job_id) as session:
                await reserve(session, job(j.doc_id, bucket))
        assert busy.value.http_status == 409

        await owner.execute("UPDATE pipeline_job SET reservation_put_started_at = clock_timestamp() - interval '11 minutes'")
        await reconcile_reservations(pool, store)
        assert await snapshot(owner, j) is None and await receipt(owner, j) is None
        result = await owner.fetchrow("SELECT outcome, result_code, doc_lineage_key, trace_id FROM pipeline_job_result WHERE job_id = $1", UUID(j.job_id))
        assert tuple(result) == ("abandoned", "OPS:RAW_PUT_UNKNOWN", j.doc_id, j.trace_id)
        shown = await intake.get(j.job_id)
        assert (shown.status, shown.errors) == ("failed", ["OPS:RAW_PUT_UNKNOWN"])
        assert await owner.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'doc_upload'") == 0

        again = job(j.doc_id, bucket)
        async with intake.upload_session(again.job_id) as session:
            await reserve(session, again)
        assert (await snapshot(owner, again))["job_status"] == "reserved"
    scene(go)


def test_a_put_that_did_arrive_is_received_however_late_it_is_looked_at():
    async def go(s3, bucket, owner, pool, store):
        j = job("IT-FIN-982", bucket)
        await started(owner, pool, j, 600)
        version = await put(s3, bucket, j)
        await reconcile_reservations(pool, store)
        row = await receipt(owner, j)
        assert (row["via"], row["object_version_id"], row["job_status"]) == ("reconcile", version, "pending")
    scene(go)


def test_a_store_that_cannot_be_read_closes_nothing():
    class Down(OriginalStore):
        def find_reserved(self, *args, **kwargs):
            raise TimeoutError

    async def go(s3, bucket, owner, pool, store):
        j = job("IT-FIN-983", bucket)
        await started(owner, pool, j, 600)
        await reconcile_reservations(pool, Down(S3Storage(s3, bucket)))
        assert (await snapshot(owner, j))["job_status"] == "reserved"
    scene(go)
