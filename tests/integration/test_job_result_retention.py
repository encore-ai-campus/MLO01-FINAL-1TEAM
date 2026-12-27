"""작업 결과 보관 일수(retention_policy.job_result_keep_days) 정리 뒤에도 늦게 도는 옛 업로드가 새 판을 덮지 않음(불변식 8).

늦는 길: 원본 PUT 뒤 접수 기록 전에 끊긴 예약(`reserved`)은 같은 문서의 뒤 업로드를 막지 않고(CLAIM_SQL 은 pending ·
processing 만 봄), 예약 대조가 원본을 찾으면 그때 작업이 됨. 워커는 같은 계보의 결과 행(done · skipped)으로 순서를 가르므로,
정리 함수(fn_purge_pipeline_job_results)는 같은 문서에 작업 행(예약 · 대기 · 처리 중)이 남은 동안 그 문서의 결과 행을 지우지
않음. 작업이 모두 끝나면 결과 행은 보관 일수대로 지워짐.
"""
import asyncio
import hashlib
from uuid import UUID, uuid4

from test_api_rate_limits import FIN, isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import DOC, buckets, one, outcome, prepare, tokenizer, upload, versions
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import worker
from rag_pipeline.intake_store import Job, PgIntake, Reservation
from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.storage import OriginalStore, S3Storage

__all__ = ["tokenizer"]


async def dangling_upload(pool, s3, raw, text) -> Job:
    """원본 PUT 까지 하고 접수 기록 전에 끊긴 업로드(앱이 멈춤): 작업 행은 reserved 로 남음."""
    data = text.encode()
    j = Job(str(uuid4()), str(FIN), DOC, f"s3://{raw}/{DOC}.md", None, hashlib.sha256(data).hexdigest(), str(uuid4()),
            trace_id="adm-late")
    async with PgIntake(pool).upload_session(j.job_id) as session:
        await session.reserve(j.job_id, DOC, uploader=j.uploader, new_doc=False, trace_id=j.trace_id,
                              reservation=Reservation(j.intake_id, "official_policy", []))
        await session.prepare_put(j.job_id, j.sha256, len(data))
        await asyncio.to_thread(s3.put_object, Bucket=raw, Key=f"{DOC}.md", Body=data,
                                Metadata={"intake_id": j.intake_id, "uploaded_by": j.uploader})
    return j


async def purge_after_keep_days(owner, batch) -> int:
    """7일 보관으로 저장하고 이 문서의 결과 행을 8일 전으로 → 03:00 정리(rag_batch)가 실제 정리 함수로 지운 수."""
    await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('retention_policy',"
                        " '{\"chunk_keep_versions\": 5, \"chunk_keep_years\": 3, \"audit_db_keep_quarters\": 4,"
                        " \"job_result_keep_days\": 7}') ON CONFLICT (setting_key) DO NOTHING")
    await owner.execute("UPDATE pipeline_job_result SET finished_at = now() - interval '8 days' WHERE doc_lineage_key = $1", DOC)
    return await batch.fetchval("SELECT fn_purge_pipeline_job_results()")


async def recover_late(owner, pool, s3, raw, task, job: Job):
    """예약 대조가 옛 원본을 찾아 작업으로 올림(늦게) → 워커가 처리. 그 결과 행을 돌려줌."""
    await owner.execute("UPDATE pipeline_job SET reservation_put_started_at = clock_timestamp() - interval '11 minutes'"
                        " WHERE job_id = $1", UUID(job.job_id))
    await reconcile_reservations(pool, OriginalStore(S3Storage(s3, raw)))
    assert await owner.fetchval("SELECT job_status FROM pipeline_job WHERE job_id = $1", UUID(job.job_id)) == "pending"
    await one(task, pool)
    return await outcome(owner, UUID(job.job_id))


async def current_markdown(owner) -> str:
    return await owner.fetchval("SELECT v.raw_markdown FROM document d JOIN document_version v"
                                " ON v.version_id = d.current_version_id WHERE d.doc_id = $1", DOC)


def test_late_old_upload_stays_superseded_while_its_reservation_keeps_the_newer_result_row(tokenizer):
    async def go(s3, raw):
        await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool, \
                   role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            old = await dangling_upload(pool, s3, raw, doc(DOC, title="결과 보관", start="2025-01-01", body="## 제1조\n옛 내용.\n"))
            new = await upload(pool, s3, raw, doc(DOC, title="결과 보관", start="2026-01-01", body="## 제1조\n새 내용.\n"))
            await one(task, pool)
            assert (await outcome(owner, UUID(new.job_id)))["outcome"] == "done"

            purged = await purge_after_keep_days(owner, batch)

            late = await recover_late(owner, pool, s3, raw, task, old)
            current = await current_markdown(owner)
            assert "새 내용" in current and "옛 내용" not in current, (purged, late["outcome"], late["result_code"])
            assert (late["outcome"], late["result_code"]) == ("skipped", "SKIP:SUPERSEDED")
            assert list(await versions(owner)) == ["v1.0"]
            assert purged == 0  # 옛 예약이 남아 있어 이 문서의 결과 행은 남음

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_reupload_of_the_current_content_still_supersedes_a_late_reservation_after_purge(tokenizer):
    """현행 A 게시 → 내용이 다른 B 의 원본 PUT 뒤 예약만 남음 → A 와 같은 내용을 다시 올려 SKIP:UNCHANGED → 정리.
    마지막 A 는 판을 만들지 않아 그 결과 행만 B 보다 새 업로드가 있었음을 안다. B 가 끝난 뒤에는 결과 행이 모두 지워짐."""
    async def go(s3, raw):
        await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool, \
                   role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            a_text = doc(DOC, title="결과 보관", start="2026-01-01", body="## 제1조\n현행 내용.\n")
            first = await upload(pool, s3, raw, a_text)
            await one(task, pool)
            assert (await outcome(owner, UUID(first.job_id)))["outcome"] == "done"
            b = await dangling_upload(pool, s3, raw, doc(DOC, title="결과 보관", start="2025-01-01", body="## 제1조\n옛 내용.\n"))
            again = await upload(pool, s3, raw, a_text)
            await one(task, pool)
            r = await outcome(owner, UUID(again.job_id))
            assert (r["outcome"], r["result_code"]) == ("skipped", "SKIP:UNCHANGED")

            purged = await purge_after_keep_days(owner, batch)

            late = await recover_late(owner, pool, s3, raw, task, b)
            current = await current_markdown(owner)
            assert "현행 내용" in current and "옛 내용" not in current, (purged, late["outcome"], late["result_code"])
            assert (late["outcome"], late["result_code"]) == ("skipped", "SKIP:SUPERSEDED")
            assert list(await versions(owner)) == ["v1.0"]
            assert purged == 0  # B 의 예약이 남은 동안 이 문서의 결과 행은 정리되지 않음

            assert await owner.fetchval("SELECT count(*) FROM pipeline_job WHERE doc_lineage_key = $1", DOC) == 0
            assert await purge_after_keep_days(owner, batch) == 3  # 첫 A · 다시 올린 A · B
            assert await owner.fetchval("SELECT count(*) FROM pipeline_job_result WHERE doc_lineage_key = $1", DOC) == 0

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_upload_after_a_source_version_is_deleted_publishes_once_result_rows_are_purged(tokenizer):
    """원천에서 옛 판이 판 지정으로 지워져도(퇴사자 폐기의 판 삭제 등) 정리 함수가 결과 행을 지운 뒤에는 새 업로드가 게시됨."""
    async def go(s3, raw):
        await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool, \
                   role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, OriginalStore(S3Storage(s3, raw)), CountingEmbedder(), tokenizer)
            jobs = []
            for start, body in (("2025-01-01", "첫째"), ("2025-06-01", "둘째")):
                jobs.append(await upload(pool, s3, raw, doc(DOC, title="판 지움", start=start, body=f"## 제1조\n{body} 내용.\n")))
                await one(task, pool)
            await asyncio.to_thread(s3.delete_object, Bucket=raw, Key=f"{DOC}.md", VersionId=jobs[0].object_version)
            # 결과 행이 남은 동안은 지워진 판의 결과 행 때문에 건너뜀(목록을 읽은 뒤 올라온 판과 구별 못 함)
            third = await upload(pool, s3, raw, doc(DOC, title="판 지움", start="2026-01-01", body="## 제1조\n셋째 내용.\n"))
            await one(task, pool)
            assert (await outcome(owner, UUID(third.job_id)))["result_code"] == "SKIP:SUPERSEDED"
            assert await purge_after_keep_days(owner, batch) == 3

            last = await upload(pool, s3, raw, doc(DOC, title="판 지움", start="2026-06-01", body="## 제1조\n넷째 내용.\n"))
            await one(task, pool)
            r = await outcome(owner, UUID(last.job_id))
            assert (r["outcome"], r["result_code"]) == ("done", None)
            assert "넷째 내용" in await current_markdown(owner)

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
