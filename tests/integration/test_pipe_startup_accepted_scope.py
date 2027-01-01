"""PIPE 기동 확인 `ingest_accepted_scope`(회신 30차 1-4): 증분 20261220_01 이 없는 DB 에서는 서버 · 워커가 기능 이름을 대고
멈추고, 있으면 확인을 지나 다음 단계로 감. 실권한 PG 17, `rag_pipeline` 로그인."""
import asyncio
import contextlib

import pytest
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from integration_common import INCREMENTS
from test_api_rate_limits import isolated_db

from rag_pipeline import main as pipeline_main
from rag_pipeline import worker

BEFORE = ("20261208_03_api_rate_limits", "20261208_01_ingest_reservation_recovery", "20261208_02_document_archive_pin",
          "20261208_04_pipeline_intake_audit", "20261209_03_settings", "20261210_01_document_workflow_review")
# 팀 DB 의 rag_pipeline 열 단위 UPDATE(증분 20261208_01 · 20261210_01 까지). 접수 범위 두 열은 없음(회신 30차 1-5)
PIPE_UPDATE = ("job_status", "intake_id", "locked_at", "locked_by", "attempt_count", "next_run_at", "reservation_intake_id",
               "reservation_uploaded_by", "reservation_source_type", "reservation_warnings", "reservation_sha256",
               "reservation_bytes", "reservation_put_started_at", "reservation_requires_review")


class Stop(Exception):
    pass


@contextlib.asynccontextmanager
async def _pipe_db(with_scope: bool, increments=None):
    async with isolated_db(increments or BEFORE + (("20261220_01_ingest_accepted_scope",) if with_scope else ())) as db:
        # isolated_db 가 시험용으로 준 표 단위 UPDATE 를 걷어 팀 DB 의 rag_pipeline 권한(열 단위)으로. 표 단위 REVOKE 는 열 권한도 걷음
        await db.owner.execute("REVOKE UPDATE ON pipeline_job FROM rag_pipeline")
        await db.owner.execute(f"GRANT UPDATE ({', '.join(PIPE_UPDATE)}) ON pipeline_job TO rag_pipeline")
        yield db


def _env(monkeypatch, db):
    for name, value in {
        "DATABASE_URL": db.dsn("rag_pipeline"), "RAG_DB_NAME": db.name, "RAW_BUCKET": "raw",
        "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(), "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256(),
        "EMBED_BASE_URL": "http://127.0.0.1:1/v1",  # 워커가 시작할 때 모델을 확인하러 부름: 닿지 않으면 판정하지 않고 시작함
        "RAG_DB_CONTRACT": "v2.4", "PIPE_IMAGE_DB_CONTRACT": "v2.4", "PIPE_IMAGE_DB_FEATURES": "ingest_accepted_scope",
    }.items():
        monkeypatch.setenv(name, value)


async def _serve():
    async with pipeline_main.app.router.lifespan_context(pipeline_main.app):
        pass


def test_server_and_worker_stop_naming_the_feature_without_the_increment(monkeypatch):
    async def run():
        async with _pipe_db(with_scope=False) as db:
            _env(monkeypatch, db)
            for start in (_serve, worker.main):
                with pytest.raises(RuntimeError, match="ingest_accepted_scope"):
                    await start()
    asyncio.run(run())


def test_check_before_the_strengthening_is_not_enough(monkeypatch):
    """회신 30차 1-1 전의 CHECK(등급 · 부서 짝 없음)가 걸린 DB 도 기동 실패."""
    async def run():
        async with _pipe_db(with_scope=True) as db:
            await db.owner.execute("""
                ALTER TABLE pipeline_job DROP CONSTRAINT chk_pipeline_job_accepted_scope,
                    ADD CONSTRAINT chk_pipeline_job_accepted_scope CHECK (
                        num_nonnulls(accepted_security_level, accepted_allowed_depts) = 0
                        OR (num_nonnulls(accepted_security_level, accepted_allowed_depts) = 2
                            AND job_type = 'ingest' AND accepted_security_level IN ('A', 'B', 'C', 'D')))""")
            _env(monkeypatch, db)
            for start in (_serve, worker.main):
                with pytest.raises(RuntimeError, match="ingest_accepted_scope"):
                    await start()
    asyncio.run(run())


def test_check_without_the_two_null_lines_is_not_enough(monkeypatch):
    """회신 30차 1-1 글자 그대로(등급 NOT NULL · 배열 안 NULL 두 줄 없음)인 CHECK 가 걸린 DB 도 기동 실패."""
    async def run():
        async with _pipe_db(with_scope=True) as db:
            await db.owner.execute("""
                ALTER TABLE pipeline_job DROP CONSTRAINT chk_pipeline_job_accepted_scope,
                    ADD CONSTRAINT chk_pipeline_job_accepted_scope CHECK (
                        (accepted_security_level IS NULL AND accepted_allowed_depts IS NULL)
                        OR (job_type = 'ingest' AND accepted_security_level IN ('A', 'B', 'C', 'D')
                            AND accepted_allowed_depts IS NOT NULL AND cardinality(accepted_allowed_depts) > 0
                            AND NOT (accepted_security_level IN ('A', 'B')
                                     AND ('PUBLIC' = ANY(accepted_allowed_depts) OR 'ALL_EMP' = ANY(accepted_allowed_depts)))
                            AND NOT (accepted_security_level = 'C' AND accepted_allowed_depts <> ARRAY['ALL_EMP']::text[])
                            AND NOT (accepted_security_level = 'D' AND accepted_allowed_depts <> ARRAY['PUBLIC']::text[])))""")
            _env(monkeypatch, db)
            for start in (_serve, worker.main):
                with pytest.raises(RuntimeError, match="ingest_accepted_scope"):
                    await start()
    asyncio.run(run())


def test_server_and_worker_pass_the_check_with_the_increment(monkeypatch):
    async def stop(*args, **kwargs):
        raise Stop

    def stop_sync(*args, **kwargs):
        raise Stop

    async def run():
        async with _pipe_db(with_scope=True) as db:
            _env(monkeypatch, db)
            monkeypatch.setattr(pipeline_main, "create_limiter", stop)  # 서버: 확인 바로 뒤 단계
            monkeypatch.setattr(worker, "build_original_store", stop_sync)  # 워커: 확인 바로 뒤 단계
            for start in (_serve, worker.main):
                with pytest.raises(Stop):
                    await start()
    asyncio.run(run())


@pytest.mark.parametrize("broken", ["no increment", "weak check", None])
def test_the_basis_of_the_intake_is_checked_the_same_way(monkeypatch, broken):
    """기동 확인 `ingest_accepted_basis`: 증분 20261227_06 이 없거나 역할 이름의 꼴을 보지 않는 CHECK 면 멈추고, 있으면 다음 단계로 감."""
    last = "20261227_06_doc_align"

    def stop(*args, **kwargs):
        raise Stop

    async def run():
        async with _pipe_db(True, tuple(n for n in INCREMENTS if n != last or broken != "no increment")) as db:
            if broken == "weak check":
                await db.owner.execute("ALTER TABLE pipeline_job DROP CONSTRAINT chk_pipeline_job_accepted_basis,"
                                       " ADD CONSTRAINT chk_pipeline_job_accepted_basis CHECK (accepted_role IS NULL OR job_type = 'ingest')")
            _env(monkeypatch, db)
            monkeypatch.setenv("PIPE_IMAGE_DB_FEATURES", "ingest_accepted_scope,ingest_accepted_basis")
            monkeypatch.setattr(pipeline_main, "create_limiter", stop)
            monkeypatch.setattr(worker, "build_original_store", stop)
            for start in (_serve, worker.main):
                with pytest.raises(RuntimeError if broken else Stop, match="ingest_accepted_basis" if broken else None):
                    await start()
    asyncio.run(run())
