"""파이프라인 설정(rag_pipeline.config.Config): 워커 수 · 임베딩 슬롯 · 임베딩 시간 제한을 시작 때 검증(PR #98 팀 리뷰 1 · 2).
워커 수 0 이면 워커 없이 바로 끝나고, 슬롯 0 이면 임베딩 슬롯을 끝없이 기다리며, 시간 제한 0 · 음수 · nan · inf 는 묶음 시간 상한이 아님."""
import asyncio
from unittest.mock import Mock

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
    for name, value in {"DATABASE_URL": "postgresql://unused/x", "RAW_BUCKET": "raw",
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


@pytest.mark.parametrize("backend", ["pg", "age"])
def test_pipeline_checks_the_db_release_once_right_after_the_pool(env, backend):
    """서버 시작(lifespan)과 문서 처리 워커(worker.main)는 풀을 만든 바로 뒤, 첫 DB 사용 앞에서 DB 계약 확인을 한 번 부름.
    확인 함수는 계약 환경 변수가 없으면 바로 돌아가므로(db_contract_v24.verify_pipeline_release), 이 줄이 빠지거나 늦어지면 이 시험만 잡음.
    GRAPH_BACKEND=age 면 워커는 확인 뒤에 AGE 준비 확인(풀 → 계약 확인 → AGE 준비 → S3)."""
    from contextlib import asynccontextmanager

    from rag_shared import db_contract_v24

    class Stop(Exception):
        pass

    class Conn:
        def __getattr__(self, name):  # 확인 뒤 첫 DB 사용(어떤 메서드든)에서 멈춤
            events.append(name)
            raise Stop

    class Pool(Conn):
        @asynccontextmanager
        async def acquire(self):
            events.append("acquire")
            yield Conn()

        async def close(self):
            pass

    async def create_pool(*args, **kwargs):
        events.append("pool")
        return pool

    async def verify(checked):
        assert checked is pool
        events.append("verify")

    async def age_ready(conn, graph_name):
        events.append("age_ready")

    async def loop(self, dsn, stop):  # 워커는 Worker 처리 루프(와 그 앞 배경 작업)가 DB 를 씀
        synced.append(type(self.graph_sync))
        await self.pool.fetchrow("SELECT 1")

    async def start():
        async with pipeline_main.app.router.lifespan_context(pipeline_main.app):
            pass

    pool = Pool()
    env.setattr(db_contract_v24, "verify_pipeline_release", verify)
    env.setattr(worker.asyncpg, "create_pool", create_pool)
    env.setattr(worker.boto3, "client", lambda *args, **kwargs: Mock())
    env.setattr(worker.Worker, "loop", loop)
    env.setattr(worker, "verify_age_ready", age_ready)
    env.setenv("GRAPH_BACKEND", backend)
    for run in (start, worker.main):
        events, synced = [], []
        with pytest.raises(Stop):
            asyncio.run(run())
        # 풀 다음이 확인이고, 확인은 한 번뿐이며, 그 뒤에 DB 사용이 실제로 있었음
        assert events[:2] == ["pool", "verify"] and events.count("verify") == 1 and len(events) > 2, (run.__name__, events)
        if backend == "age" and run is worker.main:
            assert events[2:4] == ["acquire", "age_ready"], events
        if run is worker.main:  # 워커가 받은 그래프 동기화: 인자를 잃으면 기본값 PgGraphSync 로 조용히 돎
            assert set(synced) == {worker.AgeGraphSync if backend == "age" else worker.PgGraphSync}, synced


def test_pipe_image_declares_ingest_accepted_scope_only_when_the_intake_writes_it(tmp_path):
    """회신 30차 1-4: PIPE 코드가 접수 범위를 쓰면 기동 확인 기능 `ingest_accepted_scope` 를 고르고, APP 은 고르지 않음.
    이 기능은 rag_pipeline 전용이라 rag_app 선언은 거부."""
    from rag_shared import db_contract_v24, image_db

    for name in ("rag_api/main.py", "rag_pipeline/main.py", "rag_pipeline/intake_store.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")
    assert "ingest_accepted_scope" not in image_db.features("PIPE", tmp_path).split(",")
    (tmp_path / "rag_pipeline/intake_store.py").write_text("accepted_allowed_depts", encoding="utf-8")
    assert image_db.features("PIPE", tmp_path).split(",")[-1] == "ingest_accepted_scope"
    assert "ingest_accepted_scope" not in image_db.features("APP", tmp_path)
    assert image_db.features("PIPE").split(",")[-1] == "ingest_accepted_scope"  # 이 저장소의 PIPE 코드
    with pytest.raises(RuntimeError, match="Invalid"):
        asyncio.run(db_contract_v24.verify_v24(Mock(), "rag_app", "ingest_accepted_scope"))
