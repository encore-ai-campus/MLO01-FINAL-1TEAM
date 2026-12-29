"""The real publish and restore workers take the pack lock before document rows."""
import asyncio
from uuid import UUID

import pytest
from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_rate_limits import isolated_db, role_pool
from test_pipeline_management import (DOC, PURGE, archived_fixture, buckets, doc, enqueue, outcome, prepare, rustfs,
                                      shift_to_middle, tokenizer, upload)

from rag_pipeline.index_dictionary import lock_dictionary


@pytest.mark.parametrize("operation", ["publish", "restore"])
def test_dictionary_commit_precedes_worker_indexing(tokenizer, operation):
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, \
                   role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as cleaner:
            owner = db.owner
            await prepare(owner)
            worker, rows, _ = await archived_fixture(owner, pool, s3, raw, bucket, tokenizer)
            if operation == "restore":
                await cleaner.fetchval(PURGE, DOC)
                await shift_to_middle(owner, rows)
                job_id = await enqueue(owner, app, rows["v1.0"]["version_id"], "rollback")
            else:
                job = await upload(pool, s3, raw, doc(DOC, title="합성 출장비", start="2027-01-01",
                                                       body="## 조문\n출장비 정산 절차를 확인합니다."))
                job_id = UUID(job.job_id)
            async with pool.acquire() as conn:
                runner = None
                try:
                    async with owner.transaction():
                        await lock_dictionary(owner, shared=False)
                        await owner.execute("""
                            INSERT INTO ontology_concept (concept_id,dict_version,canonical_term,description)
                            VALUES ('PACK-LOCK-FIXTURE','fixture-lock','출장비 정산','합성 잠금 검증')
                        """)
                        runner = asyncio.create_task(worker.run_once(conn))
                        async with asyncio.timeout(10):
                            while not await owner.fetchval("""
                                SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid=$1
                                               AND locktype='advisory' AND mode='ShareLock' AND NOT granted)
                            """, conn.get_server_pid()):
                                if runner.done():
                                    pytest.fail("worker did not wait for the dictionary lock")
                                await asyncio.sleep(.02)
                        # A worker taking the row first would make this NOWAIT fail.
                        assert await owner.fetchval("SELECT doc_id FROM document WHERE doc_id=$1 FOR UPDATE NOWAIT", DOC) == DOC
                    assert await asyncio.wait_for(runner, 10)
                finally:
                    if runner and not runner.done():
                        runner.cancel()
                        await asyncio.gather(runner, return_exceptions=True)
            result = await outcome(owner, job_id)
            assert result["outcome"] == "done"
            stamps = await owner.fetch("SELECT applied_dict_version,concept_ids FROM chunk WHERE version_id=$1", result["version_id"])
            assert stamps and all("fixture-lock" in r["applied_dict_version"] for r in stamps)
            assert any("PACK-LOCK-FIXTURE" in r["concept_ids"] for r in stamps)
            print(f"{operation}: advisory wait before document row, used committed dictionary")

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
