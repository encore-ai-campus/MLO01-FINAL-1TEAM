"""작업 결과 보관 일수(retention_policy.job_result_keep_days)로 pipeline_job_result 가 지워진 뒤에도, 늦게 도는 옛 업로드가
이미 게시된 새 판을 덮지 않음(불변식 8).

늦는 길: 원본 PUT 뒤 접수 기록 전에 끊긴 예약(`reserved`)은 같은 문서의 뒤 업로드를 막지 않고(CLAIM_SQL 은 pending ·
processing 만 봄), 예약 대조가 원본을 찾으면 그때 작업이 됨. 그 사이 새 업로드가 게시되고 그 결과 행이 정리되면, 옛 판이
더 새 판을 알아볼 기록이 결과 행뿐이던 때는 옛 내용이 현행이 됐다.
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


def test_late_old_upload_stays_superseded_after_the_newer_result_row_is_purged(tokenizer):
    async def go(s3, raw):
        await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool, \
                   role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, s3, CountingEmbedder(), tokenizer)
            old = await dangling_upload(pool, s3, raw, doc(DOC, title="결과 보관", start="2025-01-01", body="## 제1조\n옛 내용.\n"))
            new = await upload(pool, s3, raw, doc(DOC, title="결과 보관", start="2026-01-01", body="## 제1조\n새 내용.\n"))
            await one(task, pool)
            assert (await outcome(owner, UUID(new.job_id)))["outcome"] == "done"

            # 7일 보관으로 줄이고 새 판의 결과 행을 8일 전으로 → 03:00 정리(rag_batch)가 지움
            await owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('retention_policy',"
                                " '{\"chunk_keep_versions\": 5, \"chunk_keep_years\": 3, \"audit_db_keep_quarters\": 4,"
                                " \"job_result_keep_days\": 7}')")
            await owner.execute("UPDATE pipeline_job_result SET finished_at = now() - interval '8 days' WHERE job_id = $1",
                                UUID(new.job_id))
            assert await batch.fetchval("SELECT fn_purge_pipeline_job_results()") == 1
            assert await outcome(owner, UUID(new.job_id)) is None

            # 예약 대조가 옛 원본을 찾아 작업으로 올림(늦게) → 워커가 처리
            await owner.execute("UPDATE pipeline_job SET reservation_put_started_at = clock_timestamp() - interval '11 minutes'"
                                " WHERE job_id = $1", UUID(old.job_id))
            await reconcile_reservations(pool, s3, raw)
            assert await owner.fetchval("SELECT job_status FROM pipeline_job WHERE job_id = $1", UUID(old.job_id)) == "pending"
            await one(task, pool)
            late = await outcome(owner, UUID(old.job_id))
            current = await owner.fetchval("SELECT v.raw_markdown FROM document d JOIN document_version v"
                                           " ON v.version_id = d.current_version_id WHERE d.doc_id = $1", DOC)
            assert "새 내용" in current and "옛 내용" not in current, (late["outcome"], late["result_code"])
            assert (late["outcome"], late["result_code"]) == ("skipped", "SKIP:SUPERSEDED")
            assert list(await versions(owner)) == ["v1.0"]

    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_upload_after_a_source_version_is_deleted_publishes_once_result_rows_are_purged(tokenizer):
    """원천에서 옛 판이 판 지정으로 지워져도(퇴사자 폐기의 판 삭제 등) 영구인 판 기록 때문에 그 문서가 영원히 건너뛰어지지 않음."""
    async def go(s3, raw):
        await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool:
            owner = db.owner
            await prepare(owner)
            task = worker.Worker(pool, s3, CountingEmbedder(), tokenizer)
            jobs = []
            for start, body in (("2025-01-01", "첫째"), ("2025-06-01", "둘째")):
                jobs.append(await upload(pool, s3, raw, doc(DOC, title="판 지움", start=start, body=f"## 제1조\n{body} 내용.\n")))
                await one(task, pool)
            await asyncio.to_thread(s3.delete_object, Bucket=raw, Key=f"{DOC}.md", VersionId=jobs[0].object_version)
            # 결과 행이 남은 동안은 지워진 판의 결과 행 때문에 건너뜀(목록을 읽은 뒤 올라온 판과 구별 못 함)
            await upload(pool, s3, raw, doc(DOC, title="판 지움", start="2026-01-01", body="## 제1조\n셋째 내용.\n"))
            await one(task, pool)
            await owner.execute("DELETE FROM pipeline_job_result WHERE doc_lineage_key = $1", DOC)  # 보관 일수 지난 정리와 같은 결과

            last = await upload(pool, s3, raw, doc(DOC, title="판 지움", start="2026-06-01", body="## 제1조\n넷째 내용.\n"))
            await one(task, pool)
            r = await outcome(owner, UUID(last.job_id))
            assert (r["outcome"], r["result_code"]) == ("done", None)
            current = await owner.fetchval("SELECT v.raw_markdown FROM document d JOIN document_version v"
                                           " ON v.version_id = d.current_version_id WHERE d.doc_id = $1", DOC)
            assert "넷째 내용" in current

    with rustfs() as fixture:
        asyncio.run(go(*fixture))
