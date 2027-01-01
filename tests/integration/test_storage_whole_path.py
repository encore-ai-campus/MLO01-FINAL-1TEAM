"""올리기 → 처리 → 게시 → 개정 → 보관 → 정리 → 보관본에서 되돌리기를 저장소마다 한 번씩. 저장소는 회사가 하듯 환경 설정(`Config`)으로만 고름."""
import asyncio
import os
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from openapi_check import check
from storage_fakes import prepare_folder
from test_api_rate_limits import FIN, isolated_db, role_pool, user
from test_ingest_reservation_recovery import rustfs
from test_pipeline_management import DOC, PURGE, current_chunks, enqueue, one, outcome, prepare, shift_to_middle, tokenizer, versions
from test_pipeline_worker import CountingEmbedder, doc

from rag_pipeline import document_archive as archives
from rag_pipeline import ingestion, worker
from rag_pipeline.config import Config
from rag_pipeline.main import create_app
from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.storage import build_archive_store, build_original_store
from rag_shared.auth_context import get_auth_context

__all__ = ["tokenizer"]
URL = "/admin/v1/ingestion/uploads"


@pytest.fixture(params=["s3", "folder", "original in folder", "archive in folder"])
def cfg(request, tmp_path, monkeypatch):
    with rustfs() as (s3, raw):
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        s3.create_bucket(Bucket=raw + "-archive")
        s3.put_bucket_versioning(Bucket=raw + "-archive", VersioningConfiguration={"Status": "Enabled"})
        root = Path(os.environ.get("RAG_TEST_FOLDER", tmp_path)) / uuid4().hex
        folders = {space: f"file://{prepare_folder(root / space, space)}" for space in ("original", "archive")}
        original, archive = request.param in ("folder", "original in folder"), request.param in ("folder", "archive in folder")
        yield Config("postgresql://unused", s3_endpoint_url=s3.meta.endpoint_url,
                     **({"original_store": folders["original"]} if original else {"raw_bucket": raw}),
                     **({"chunk_archive_store": folders["archive"]} if archive else {"chunk_archive_bucket": raw + "-archive"}))


def _text(index: int) -> bytes:
    return doc(DOC, title="출장비 정산 기준", start=f"{2020 + index}-01-01", extra="step_next: [IT-FIN-976]\n",
               body=f"## 제1조 (기준)\n출장비 정산 자료 {index}는 영수증과 함께 제출합니다.\n").encode()


def test_a_document_lives_the_same_life_in_every_store(cfg, tokenizer):  # noqa: F811
    async def go():
        original, archive = build_original_store(cfg), build_archive_store(cfg)
        original.check(), archive.check()
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=3) as pool, role_pool(db, "rag_app") as app_role, \
                   role_pool(db, "rag_batch") as batch:
            owner = db.owner
            await prepare(owner)
            await owner.execute("UPDATE user_account SET role = 'company_admin' WHERE user_id = $1", FIN)
            app = create_app()
            app.state.cfg, app.state.active_pack, app.state.departments = cfg, "it_service", {"FIN": True, "HR": True}
            app.state.original_store, app.state.intake = original, ingestion.PgIntake(pool)
            app.state.lookup_doc, app.state.lookup_previous = ingestion.pg_lookup(pool), ingestion.pg_previous(pool)

            async def auth():
                return user(role="COMPANY_ADMIN")  # 바로 게시하는 사람
            app.dependency_overrides[get_auth_context] = auth
            task = worker.Worker(pool, original, CountingEmbedder(), tokenizer, archive_store=archive)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as web:
                async def upload(index: int) -> UUID:
                    answer = await web.post(URL, files={"file": ("a.md", _text(index))}, data={"mode": "new_version", "doc_id": DOC} if index else {"mode": "new"})
                    check(app, answer)
                    assert answer.status_code == 202, answer.text
                    return UUID(answer.json()["job_id"])

                async def published(job_id: UUID) -> UUID:
                    row = await outcome(owner, job_id)
                    assert (row["outcome"], row["result_code"]) == ("done", None), row
                    if (await owner.fetchval("SELECT current_version_id FROM document WHERE doc_id = $1", DOC)) != row["version_id"]:
                        pytest.fail("게시되지 않음")
                    return row["version_id"]

                texts = {}
                for index in range(6):
                    job_id = await upload(index)
                    await one(task, pool)
                    texts[index] = await current_chunks(owner, await published(job_id))
                # 연달아 올린 둘을 거꾸로 처리: 저장소의 판 순서대로 새것만 게시됨
                older, newer = await upload(6), await upload(7)
                await owner.execute("UPDATE pipeline_job SET created_at = created_at + interval '1 hour' WHERE job_id = $1", older)
                await one(task, pool)
                await one(task, pool)
                await published(newer)
                assert tuple(await outcome(owner, older))[:2] == ("skipped", "SKIP:SUPERSEDED")

            uris = await owner.fetch("SELECT DISTINCT object_uri FROM document_intake WHERE doc_lineage_key = $1", DOC)
            assert [r[0] for r in uris] == [f"store://original/{DOC}.md"]
            assert len(original.versions(DOC)) == 8

            rows = await versions(owner)
            low = rows["v1.0"]["version_id"]
            await owner.execute("UPDATE document_version SET created_at = NOW() - INTERVAL '4 years' WHERE version_id = $1", low)
            async with pool.acquire() as conn:
                assert await archives.archive_document(conn, archive, DOC)
                assert await archives.archive_document(conn, archive, DOC)
            pinned = (await versions(owner))["v1.0"]
            assert pinned["chunk_archive_uri"] == f"store://archive/content/{low}.json" and pinned["chunk_archive_version_id"]
            assert await batch.fetchval(PURGE, DOC) == len(texts[0]) and not await owner.fetchval("SELECT count(*) FROM chunk_history WHERE version_id = $1", low)

            await shift_to_middle(owner, rows | {"v1.6": rows[max(rows)]})
            job_id = await enqueue(owner, app_role, low, "rollback")
            await one(task, pool)
            assert tuple(await outcome(owner, job_id)) == ("done", None, low)
            assert [(c["chunk_id"], c["content"]) for c in await current_chunks(owner, low)] == [(c["chunk_id"], c["content"]) for c in texts[0]]

            # 저장은 됐는데 답을 잃은 접수: 대조가 저장소에서 찾아 확정함
            before = ingestion.PgIntake.record_intake

            async def lost(*_, **__):
                raise OSError("DB 가 끊김")
            ingestion.PgIntake.record_intake = lost
            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://fixture") as web:
                    answer = await web.post(URL, files={"file": ("a.md", _text(8))}, data={"mode": "new_version", "doc_id": DOC})
                    assert answer.status_code >= 500
            finally:
                ingestion.PgIntake.record_intake = before
            await owner.execute("UPDATE pipeline_job SET reservation_put_started_at = now() - $1::interval WHERE job_status = 'reserved'", timedelta(minutes=11))
            await reconcile_reservations(pool, original)
            await one(task, pool)
            assert len(original.versions(DOC)) == 9 and max(await versions(owner)) not in rows
        original.close(), archive.close()
    asyncio.run(go())
