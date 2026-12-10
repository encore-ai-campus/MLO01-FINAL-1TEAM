"""파이프라인 설정(rag_pipeline.config.Config): 워커 수 · 임베딩 슬롯 · 임베딩 시간 제한을 시작 때 검증(PR #98 팀 리뷰 1 · 2).
워커 수 0 이면 워커 없이 바로 끝나고, 슬롯 0 이면 임베딩 슬롯을 끝없이 기다리며, 시간 제한 0 · 음수 · nan · inf 는 묶음 시간 상한이 아님."""
import asyncio

import pytest
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256

from rag_pipeline import main as pipeline_main
from rag_pipeline import worker
from rag_pipeline.config import Config

COUNTS = {"WORKER_CONCURRENCY": "worker_concurrency", "EMBED_SLOTS": "embed_slots"}


@pytest.fixture
def env(monkeypatch):
    for name in (*COUNTS, "PIPELINE_EMBED_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"DATABASE_URL": "postgresql://unused/x", "ACTIVE_PACKS": "base,it_service", "RAW_BUCKET": "raw",
                        "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(), "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256()}.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


@pytest.mark.parametrize("name", COUNTS)
@pytest.mark.parametrize("raw", ["0", "-1", "abc", "1.5", ""])
def test_counts_must_be_whole_numbers_from_one(env, name, raw):
    env.setenv(name, raw)
    with pytest.raises(ValueError, match=f"^{name}: "):  # 오류 글에 변수 이름
        Config.from_env()


@pytest.mark.parametrize("name", COUNTS)
@pytest.mark.parametrize("raw", ["1", "2", None])
def test_counts_from_one_and_the_default_pass(env, name, raw):
    if raw is not None:
        env.setenv(name, raw)
    assert getattr(Config.from_env(), COUNTS[name]) == (int(raw) if raw else getattr(Config, COUNTS[name]))


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "abc"])
def test_embed_timeout_must_be_positive_and_finite(env, raw):
    env.setenv("PIPELINE_EMBED_TIMEOUT_S", raw)
    with pytest.raises(ValueError, match="^PIPELINE_EMBED_TIMEOUT_S: "):
        Config.from_env()


@pytest.mark.parametrize("raw", ["0.5", "30", None])
def test_embed_timeout_positive_finite_and_the_default_pass(env, raw):
    if raw is not None:
        env.setenv("PIPELINE_EMBED_TIMEOUT_S", raw)
    assert Config.from_env().embed_timeout_s == (float(raw) if raw else Config.embed_timeout_s)


def test_pipeline_app_does_not_start_with_zero_workers(env):
    pools = []

    async def create_pool(dsn, **kwargs):
        pools.append(dsn)
        raise ConnectionError("pool")  # 시작이 DB 연결까지 왔다는 표시

    async def start():
        async with pipeline_main.app.router.lifespan_context(pipeline_main.app):
            pass
    env.setattr(pipeline_main.asyncpg, "create_pool", create_pool)
    env.setenv("WORKER_CONCURRENCY", "0")
    with pytest.raises(ValueError, match="WORKER_CONCURRENCY"):
        asyncio.run(start())
    assert pools == []


def test_worker_does_not_start_with_zero_embedding_slots(env):
    started = []

    async def create_pool(dsn, **kwargs):
        started.append("pool")
        raise ConnectionError("pool")
    env.setattr(worker.asyncpg, "create_pool", create_pool)
    env.setattr(worker.boto3, "client", lambda *args, **kwargs: started.append("s3"))
    env.setenv("EMBED_SLOTS", "0")
    with pytest.raises(ValueError, match="EMBED_SLOTS"):
        asyncio.run(worker.main())
    assert started == []
