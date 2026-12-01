"""Run the pinned candidate apps using real logins against the CI container."""
import asyncio
import os
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import httpx

from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from rag_api import main as api
from rag_pipeline import main as pipeline
from rag_pipeline.ingestion import Job


async def verify():
    base = urlsplit(os.environ["RAG_TEST_DATABASE_URL"])
    if os.environ.get("GITHUB_ACTIONS") != "true" or base.hostname != "127.0.0.1" or base.port != 54329:
        raise RuntimeError("This smoke test requires the disposable GitHub Actions database")
    user_id = UUID("00000000-0000-0000-0000-000000000001")
    admin = await asyncpg.connect(base.geturl())
    try:
        await admin.execute("""
            CREATE ROLE rag_app LOGIN PASSWORD 'ci-rag-app';
            CREATE ROLE rag_pipeline LOGIN PASSWORD 'ci-rag-pipeline';
            CREATE ROLE rag_batch LOGIN;
            CREATE ROLE rag_admin LOGIN;
            CREATE ROLE rag_monitor LOGIN;
        """)
        await admin.execute("CREATE DATABASE rag_v21_service_ci")
    finally:
        await admin.close()

    database = base._replace(path="/rag_v21_service_ci")
    admin = await asyncpg.connect(database.geturl())
    try:
        await admin.execute(Path(os.environ["RAG_INIT_SQL"]).read_text(encoding="utf-8"))
        await admin.execute(Path(os.environ["RAG_ROLE_SQL"]).read_text(encoding="utf-8"))
        await admin.execute(
            "INSERT INTO user_account (user_id, email, name, status) VALUES ($1, $2, $3, 'active')",
            user_id, "fixture@example.invalid", "Synthetic uploader",
        )
    finally:
        await admin.close()

    def dsn(role, password):
        return database._replace(netloc=f"{role}:{password}@{base.hostname}:{base.port}").geturl()

    settings = {
        "ACTIVE_PACKS": "base,it_service",
        "DB_POOL_SIZE": "1",
        "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(),
        "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),
        "VECTOR_CHANNEL_ENABLED": "false",
        "LLM_BASE_URL": "",
        "RAW_BUCKET": "isolated-fixture",
    }
    job_id = uuid4()
    object_store = SimpleNamespace(get_bucket_versioning=lambda **_: {"Status": "Enabled"})
    with patch.dict(os.environ, {**settings, "DATABASE_URL": dsn("rag_pipeline", "ci-rag-pipeline")}):
        with patch.object(pipeline.boto3, "client", return_value=object_store):
            app = pipeline.create_app()
            async with app.router.lifespan_context(app):
                assert app.state.departments["HR"]
                intake = app.state.intake
                assert await intake.pool.fetchval("SELECT session_user") == "rag_pipeline"
                job = Job(str(job_id), str(user_id), "CI-ROLE-SMOKE", "fixture/content", "1", "a" * 64)
                await intake.record_intake(job, source_type="official_policy", detail={"fixture": True}, ip=None)
                assert (await intake.get(str(job_id))).status == "accepted"
                assert await intake.pool.fetchval(
                    "SELECT count(*) FROM auth_audit_log WHERE action='doc_upload'"
                ) == 1

    with patch.dict(os.environ, {**settings, "DATABASE_URL": dsn("rag_app", "ci-rag-app")}):
        check_db = runpy.run_path(os.environ["RAG_VERIFY_DB_SCRIPT"])["check"]
        with patch.dict(os.environ, {"RAG_DB_CONTRACT": "v2.1", "RAG_DB_NAME": "rag_v21_service_ci"}):
            await check_db()
        with patch.dict(os.environ, {"RAG_DB_CONTRACT": "v1.12", "RAG_DB_NAME": "rag_dev"}):
            try:
                await check_db()
            except RuntimeError as exc:
                if str(exc) != "Unexpected DB identity":
                    raise
            else:
                raise AssertionError("Legacy APP01 preflight accepted the v2.1 database")
        app = api.create_app()
        async with app.router.lifespan_context(app):
            assert await app.state.pool.fetchval("SELECT session_user") == "rag_app"
            assert await app.state.pool.fetchval(
                "SELECT process_status FROM document_ingest_queue WHERE raw_id=$1", job_id
            ) == "pending"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                result = await client.post("/api/v1/search/documents", json={"query": "업무 규정", "limit": 10})
                result.raise_for_status()
                assert isinstance(result.json()["documents"], list)

    print("PASS: candidate RAG search and pipeline intake use separate non-superuser logins")


if __name__ == "__main__":
    asyncio.run(verify())
