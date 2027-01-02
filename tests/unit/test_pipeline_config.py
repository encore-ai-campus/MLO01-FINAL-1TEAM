"""파이프라인 설정(rag_pipeline.config.Config): 워커 수 · 임베딩 슬롯 · 임베딩 시간 제한을 시작 때 검증(PR #98 팀 리뷰 1 · 2).
워커 수 0 이면 워커 없이 바로 끝나고, 슬롯 0 이면 임베딩 슬롯을 끝없이 기다리며, 시간 제한 0 · 음수 · nan · inf 는 묶음 시간 상한이 아님."""
import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fakes import tiny_tokenizer_path, tiny_tokenizer_sha256
from storage_fakes import MemoryArchiveStore, MemoryOriginalStore

from rag_pipeline import chunk_history_migrate
from rag_pipeline import main as pipeline_main
from rag_pipeline import server_check, worker
from rag_pipeline.config import Config
from rag_shared import db_contract_v24
from rag_shared.server_state import Probe

COUNTS = {"WORKER_CONCURRENCY": "worker_concurrency", "EMBED_SLOTS": "embed_slots"}


@pytest.fixture
def env(monkeypatch):
    for name in (*COUNTS, "PIPELINE_EMBED_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"DATABASE_URL": "postgresql://unused.invalid/x", "RAW_BUCKET": "raw",
                        "EMBED_BASE_URL": "http://127.0.0.1:1/v1",  # 시작할 때 모델을 확인하러 부름: 닿지 않으면 그대로 시작함
                        "EMBED_TOKENIZER_PATH": tiny_tokenizer_path(), "EMBED_TOKENIZER_SHA256": tiny_tokenizer_sha256()}.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


@pytest.mark.parametrize("values, ok", [
    ({}, True),
    ({"PIPE_S3_READ_TIMEOUT_S": "100"}, True),   # 5 × (3 × 5 + 1 + 100) + 15 = 595초
    ({"PIPE_S3_READ_TIMEOUT_S": "101"}, False),  # 600초
    ({"PIPE_S3_CONNECT_TIMEOUT_S": "60"}, False),
    ({"PIPE_S3_READ_TIMEOUT_S": "101", "RECONCILE_STALE_MINUTES": "11"}, True),
    ({"RECONCILE_STALE_MINUTES": "3"}, True),   # 기본값의 가장 긴 시간은 170초
    ({"RECONCILE_STALE_MINUTES": "2"}, False),
])
def test_one_put_must_end_before_the_reconcile_gives_it_up(env, values, ok):
    """대조는 10분 넘은 예약의 원본이 없으면 포기함(16차 회신 3절 #5): 저장이 아직 돌고 있을 수 있는 설정은 시작하지 않음."""
    for name, value in values.items():
        env.setenv(name, value)
    if ok:
        Config.from_env()
        return
    with pytest.raises(ValueError, match="PIPE_S3_READ_TIMEOUT_S.*RECONCILE_STALE_MINUTES"):
        Config.from_env()


def test_the_number_of_put_attempts_is_fixed_not_taken_from_the_environment(env):
    from rag_pipeline.storage.s3 import make_s3_client
    for name, value in {"AWS_MAX_ATTEMPTS": "50", "AWS_RETRY_MODE": "standard", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        env.setenv(name, value)
    assert make_s3_client(Config.from_env()).meta.config.retries == {"mode": "legacy", "total_max_attempts": 5}


@pytest.mark.parametrize("name", COUNTS)
@pytest.mark.parametrize("raw", ["0", "-1", "abc", "1.5", ""])
def test_counts_must_be_whole_numbers_from_one(env, name, raw):
    env.setenv(name, raw)
    with pytest.raises(ValueError, match=f"^{name}: "):  # 오류 글에 변수 이름
        Config.from_env()


def test_worker_metrics_open_inside_this_server_unless_asked(env):
    env.delenv("WORKER_METRICS_PORT", raising=False)
    cfg = Config.from_env()
    assert (cfg.worker_metrics_port, cfg.worker_metrics_address) == (9108, "127.0.0.1")
    env.setenv("WORKER_METRICS_PORT", "0")
    env.setenv("WORKER_METRICS_ADDRESS", "192.0.2.7")
    assert (Config.from_env().worker_metrics_port, Config.from_env().worker_metrics_address) == (0, "192.0.2.7")
    for raw in ("-1", "65536", "abc", ""):
        env.setenv("WORKER_METRICS_PORT", raw)
        with pytest.raises(ValueError, match="^WORKER_METRICS_PORT: "):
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
    env.setattr(worker, "build_original_store", lambda *args, **kwargs: started.append("store"))
    env.setenv("EMBED_SLOTS", "0")
    with pytest.raises(ValueError, match="EMBED_SLOTS"):
        asyncio.run(worker.main())
    assert started == []


@pytest.mark.parametrize("backend", ["pg", "age"])
def test_pipeline_checks_the_db_release_once_right_after_the_pool(env, backend):
    """서버 시작(lifespan)과 문서 처리 워커(worker.main)는 풀을 만든 바로 뒤, 첫 DB 사용 앞에서 DB 계약 확인을 한 번 부름.
    확인 함수는 계약 환경 변수가 없으면 바로 돌아가므로(db_contract_v24.verify_pipeline_release), 이 줄이 빠지거나 늦어지면 이 시험만 잡음.
    GRAPH_BACKEND=age 면 워커는 확인 뒤에 AGE 준비 확인(풀 → 계약 확인 → 모르는 권한 설정 → AGE 준비 → S3)."""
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

        async def fetch(self, sql, *args):  # 워커: 모르는 권한 설정이 없음
            events.append("permissions")
            return []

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
    env.setattr(worker, "build_original_store", lambda *args, **kwargs: MemoryOriginalStore())
    env.setattr(worker, "build_archive_store", lambda *args, **kwargs: None)
    env.setattr(worker.Worker, "loop", loop)
    env.setattr(worker, "verify_age_ready", age_ready)
    env.setattr(worker, "watch_dictionary", lambda watched: followed.append(watched) or asyncio.sleep(0))
    env.setenv("GRAPH_BACKEND", backend)
    for run in (start, worker.main):
        events, synced, followed = [], [], []
        with pytest.raises(Stop):
            asyncio.run(run())
        # 풀 다음이 확인이고, 확인은 한 번뿐이며, 그 뒤에 DB 사용이 실제로 있었음
        assert events[:2] == ["pool", "verify"] and events.count("verify") == 1 and len(events) > 2, (run.__name__, events)
        if backend == "age" and run is worker.main:
            assert events[3:5] == ["acquire", "age_ready"], events
        if run is worker.main:
            assert events[2] == "permissions", events
            # 워커가 받은 그래프 동기화: 인자를 잃으면 기본값 PgGraphSync 로 조용히 돎
            assert set(synced) == {worker.AgeGraphSync if backend == "age" else worker.PgGraphSync}, synced
            assert followed == [pool]  # 사전 따라가기를 켬


class _StubPool:
    def __init__(self) -> None:
        self.closed = False

    @asynccontextmanager
    async def acquire(self):
        yield object()

    async def fetch(self, sql, *args) -> list:
        return []

    async def close(self) -> None:
        self.closed = True


class _BlockingStore:
    def __init__(self, release: threading.Event) -> None:
        self._release = release
        self.closed = False

    def check(self) -> None:
        self._release.wait(timeout=5.0)

    def close(self) -> None:
        self.closed = True


def _setup_pipeline_lifespan(env, pool: _StubPool) -> None:
    async def create_pool(*args, **kwargs):
        return pool

    async def verify(_pool):
        pass

    async def fake_limiter(_pool, *, publisher=False):
        return None

    async def fake_snapshot(_conn, current=None):
        return object()

    env.setattr(db_contract_v24, "verify_pipeline_release", verify)
    env.setattr(pipeline_main.asyncpg, "create_pool", create_pool)
    env.setattr(pipeline_main, "create_limiter", fake_limiter)
    env.setattr(pipeline_main, "load_pipe_snapshot", fake_snapshot)
    env.setattr(pipeline_main, "check_readable", verify)


def test_pipeline_app_lifespan_checks_original_store_with_timeout(env):
    async def run_lifespan():
        app = pipeline_main.create_app()
        async with app.router.lifespan_context(app), asyncio.timeout(5):
            while not app.state.servers["original_store"].probes[0].looked:  # 상태를 묻는 일이 돌고 있음
                await asyncio.sleep(0.01)

    pool = _StubPool()
    _setup_pipeline_lifespan(env, pool)
    seen_timeouts: list[float] = []
    real_check = pipeline_main.check_store
    store = MemoryOriginalStore("raw")

    async def spy_check(target, *, timeout_s: float) -> None:
        seen_timeouts.append(timeout_s)
        await real_check(target, timeout_s=timeout_s)

    env.setenv("PIPE_S3_IO_TIMEOUT_S", "7.5")
    env.setattr(pipeline_main, "build_original_store", lambda _cfg, **_: store)
    env.setattr(pipeline_main, "check_store", spy_check)
    asyncio.run(run_lifespan())
    assert seen_timeouts == [7.5] and store.closed and pool.closed

    pool = _StubPool()
    _setup_pipeline_lifespan(env, pool)
    bad_store = MemoryOriginalStore("raw", versioning_enabled=False)
    env.setattr(pipeline_main, "build_original_store", lambda _cfg, **_: bad_store)
    env.setattr(pipeline_main, "check_store", real_check)
    with pytest.raises(RuntimeError, match="버전 관리"):
        asyncio.run(run_lifespan())
    assert bad_store.closed and pool.closed

    pool = _StubPool()
    _setup_pipeline_lifespan(env, pool)
    release = threading.Event()
    slow_store = _BlockingStore(release)
    env.setenv("PIPE_S3_IO_TIMEOUT_S", "0.05")
    env.setattr(pipeline_main, "build_original_store", lambda _cfg, **_: slow_store)
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(run_lifespan())
    finally:
        release.set()
    assert slow_store.closed and pool.closed


def test_worker_startup_checks_original_and_archive_stores_with_timeouts(env):
    async def verify(_pool):
        pass

    async def noop_loop(self, dsn, stop):
        loops.append(self.name)

    env.setattr(db_contract_v24, "verify_pipeline_release", verify)
    env.setattr(worker.Worker, "loop", noop_loop)
    env.setenv("WORKER_CONCURRENCY", "1")
    env.setenv("PIPE_S3_IO_TIMEOUT_S", "12.5")
    env.setenv("PIPE_ARCHIVE_IO_TIMEOUT_S", "4.5")
    env.setenv("CHUNK_ARCHIVE_BUCKET", "archive")

    pool = _StubPool()
    loops: list[str] = []
    orig = MemoryOriginalStore("raw")
    recovery = MemoryOriginalStore("raw")
    arch = MemoryArchiveStore("archive")
    built = iter([orig, recovery, MemoryOriginalStore("raw")])  # 셋째는 상태를 묻는 연결
    checked: list[tuple[object, float]] = []
    real_check = worker.check_store

    async def spy_check(target, *, timeout_s: float) -> None:
        checked.append((target, timeout_s))
        await real_check(target, timeout_s=timeout_s)

    async def create_pool(*args, **kwargs):
        return pool

    env.setattr(worker.asyncpg, "create_pool", create_pool)
    env.setattr(worker, "build_original_store", lambda *args, **kwargs: next(built))
    env.setattr(worker, "build_archive_store", lambda _cfg: arch)
    env.setattr(worker, "check_store", spy_check)
    env.setattr(server_check, "Engines", lambda *a, **kw: SimpleNamespace(probes=lambda urls, **_: [Probe(AsyncMock()) for _ in urls]))
    asyncio.run(worker.main())
    assert checked == [(orig, 12.5), (arch, 4.5)]
    assert len(loops) == 1 and orig.closed and recovery.closed and arch.closed and pool.closed

    # 보관 버킷 없이도 원천 기동 확인을 수행하고 실패 시 워커 루프를 시작하지 않는다.
    pool = _StubPool()
    loops = []
    bad_orig = MemoryOriginalStore("raw", versioning_enabled=False)
    recovery2 = MemoryOriginalStore("raw")
    built2 = iter([bad_orig, recovery2])
    env.delenv("CHUNK_ARCHIVE_BUCKET", raising=False)
    env.setattr(worker, "build_original_store", lambda *args, **kwargs: next(built2))
    env.setattr(worker, "build_archive_store", lambda _cfg: None)
    env.setattr(worker, "check_store", real_check)
    with pytest.raises(RuntimeError, match="버전 관리"):
        asyncio.run(worker.main())
    assert loops == [] and bad_orig.closed and recovery2.closed and pool.closed

    pool = _StubPool()
    loops = []
    release = threading.Event()
    slow_orig = _BlockingStore(release)
    recovery3 = MemoryOriginalStore("raw")
    built3 = iter([slow_orig, recovery3])
    env.setenv("PIPE_S3_IO_TIMEOUT_S", "0.05")
    env.setattr(worker, "build_original_store", lambda *args, **kwargs: next(built3))
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(worker.main())
    finally:
        release.set()
    assert loops == [] and slow_orig.closed and recovery3.closed and pool.closed


def test_chunk_history_migrate_cli_checks_only_archive_store_with_timeout(env):
    class _StubConn:
        def __init__(self) -> None:
            self.closed = False

        async def close(self) -> None:
            self.closed = True

        def is_closed(self) -> bool:
            return self.closed

        async def fetchval(self, sql, *args):  # 교체 중이 아님: 문의 잠금은 잡히고 기록은 없음
            return True if "advisory" in sql else None

        async def execute(self, sql, *args) -> None: ...

    connected: list[str] = []
    migrated: list[object] = []

    async def fake_connect(dsn, **kwargs):
        connected.append(dsn)
        return conn

    async def fake_migrate(_conn, *, archive_store=None, **kwargs):
        migrated.append(archive_store)
        return chunk_history_migrate.MigrationReport(dry_run=True)

    env.setattr(chunk_history_migrate.asyncpg, "connect", fake_connect)
    env.setattr(chunk_history_migrate, "migrate_chunk_history", fake_migrate)
    env.setenv("CHUNK_ARCHIVE_BUCKET", "archive")
    env.setenv("PIPE_ARCHIVE_IO_TIMEOUT_S", "6.25")
    assert not hasattr(chunk_history_migrate, "build_original_store")

    # 1. 정상: 보관 저장소만 archive_io_timeout_s 상한으로 확인한 뒤 연결 · 실행
    conn = _StubConn()
    arch = MemoryArchiveStore("archive")
    checked: list[tuple[object, float]] = []
    real_check = chunk_history_migrate.check_store

    async def spy_check(target, *, timeout_s: float) -> None:
        checked.append((target, timeout_s))
        await real_check(target, timeout_s=timeout_s)

    env.setattr(chunk_history_migrate, "build_archive_store", lambda _cfg: arch)
    env.setattr(chunk_history_migrate, "check_store", spy_check)
    report = asyncio.run(chunk_history_migrate.run_cli(["--dry-run"]))
    assert report.dry_run is True
    assert checked == [(arch, 6.25)] and migrated == [arch] and len(connected) == 1
    assert conn.closed and arch.closed

    # 2. 버전 관리 꺼짐: DB 연결 전에 실패하고 archive_store 를 닫음
    connected.clear()
    migrated.clear()
    bad_arch = MemoryArchiveStore("archive", versioning_enabled=False)
    env.setattr(chunk_history_migrate, "build_archive_store", lambda _cfg: bad_arch)
    env.setattr(chunk_history_migrate, "check_store", real_check)
    with pytest.raises(RuntimeError, match="판 ID 를 주지 않습니다"):
        asyncio.run(chunk_history_migrate.run_cli(["--dry-run"]))
    assert connected == [] and migrated == [] and bad_arch.closed

    # 3. 시간 초과: archive_io_timeout_s 에서 TimeoutError 로 중단하고 archive_store 를 닫음
    release = threading.Event()
    slow_arch = _BlockingStore(release)
    env.setenv("PIPE_ARCHIVE_IO_TIMEOUT_S", "0.05")
    env.setattr(chunk_history_migrate, "build_archive_store", lambda _cfg: slow_arch)
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(chunk_history_migrate.run_cli(["--dry-run"]))
    finally:
        release.set()
    assert connected == [] and migrated == [] and slow_arch.closed

    # 4. 보관 버킷 미설정: check_store 건너뛰고 정상 실행
    conn = _StubConn()
    env.delenv("CHUNK_ARCHIVE_BUCKET", raising=False)
    env.setattr(chunk_history_migrate, "build_archive_store", lambda _cfg: None)
    report = asyncio.run(chunk_history_migrate.run_cli(["--dry-run"]))
    assert report.dry_run is True and migrated == [None] and len(connected) == 1 and conn.closed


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
    assert image_db.features("PIPE").split(",")[-3:] == ["ingest_accepted_scope", "upload-formats", "ingest_accepted_basis"]  # 이 저장소의 PIPE 코드
    with pytest.raises(RuntimeError, match="Invalid"):
        asyncio.run(db_contract_v24.verify_v24(Mock(), "rag_app", "ingest_accepted_scope"))


def test_pipe_image_declares_ingest_accepted_basis_only_when_the_intake_writes_it(tmp_path):
    """접수가 역할과 문서 종류를 남기는 PIPE 만 기동 확인 `ingest_accepted_basis`(20261227_06)를 고름. rag_app 선언은 거부."""
    from rag_shared import db_contract_v24, image_db

    for name in ("rag_api/main.py", "rag_pipeline/main.py", "rag_pipeline/intake_store.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("accepted_allowed_depts", encoding="utf-8")
    assert "ingest_accepted_basis" not in image_db.features("PIPE", tmp_path)
    (tmp_path / "rag_pipeline/intake_store.py").write_text("accepted_role", encoding="utf-8")
    assert image_db.features("PIPE", tmp_path).split(",")[-1] == "ingest_accepted_basis"
    assert "ingest_accepted_basis" not in image_db.features("APP", tmp_path)
    with pytest.raises(RuntimeError, match="Invalid"):
        asyncio.run(db_contract_v24.verify_v24(Mock(), "rag_app", "ingest_accepted_basis"))
