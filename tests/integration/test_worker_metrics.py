"""워커의 지표를 실제 PG · 워커 · 포트로: 끝낸 작업과 대조는 늘고, DB 의 수는 `rag_pipeline` 권한으로 읽은 것이며, 못 읽으면 나오지 않음."""
import asyncio
import re
import socket
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
from fakes import real_tokenizer_path
from prometheus_client.parser import text_string_to_metric_families
from storage_fakes import MemoryArchiveStore, MemoryOriginalStore
from test_pipeline_worker import CountingEmbedder, _own_rows, doc, make, run_all, tok, upload  # noqa: F401

from rag_pipeline import chunk_history, document_archive, reconcile, worker, worker_metrics
from rag_pipeline.intake_store import PgIntake
from rag_pipeline.ingestion import Reservation
from rag_shared import metrics
from rag_shared.current_version import today_kst

OLD = "UPDATE document_version SET created_at = now() - interval '4 years' WHERE doc_id = $1"


def shown() -> dict[tuple, float]:
    text = metrics.generate_latest(metrics.registry(metrics.WORKER)).decode()
    return {(s.name, *s.labels.values()): s.value for family in text_string_to_metric_families(text) for s in family.samples
            if not s.name.endswith("_bucket")}


async def grown(act) -> dict[tuple, float]:
    before = shown()
    await act()
    return {key: value - before.get(key, 0) for key, value in shown().items() if value != before.get(key, 0)}


def as_pipeline(dsn: str) -> str:
    parsed = urlsplit(dsn)
    return parsed._replace(netloc=f"rag_pipeline@{parsed.hostname}:{parsed.port}").geturl()


def test_finished_jobs_are_counted_by_outcome_after_the_commit(with_pool, tok):
    async def go(pool):
        store = MemoryOriginalStore()

        async def published():
            await upload(pool, store, doc("IT-FIN-890"), "IT-FIN-890")
            await run_all(pool, make(pool, store, tok))
        growth = await grown(published)
        assert growth[("pipeline_documents_total", "done")] == 1 and growth[("rag_ingest_duration_seconds_count",)] == 1
        assert growth[("rag_ingest_embed_slot_wait_seconds_count",)] == 1 and growth[("pipeline_last_success_timestamp_seconds",)] > 0
        assert 0 <= growth[("rag_ingest_duration_seconds_sum",)] < 60

        async def unchanged():
            await upload(pool, store, doc("IT-FIN-890"), "IT-FIN-890")
            await run_all(pool, make(pool, store, tok))
        growth = await grown(unchanged)
        assert growth[("pipeline_documents_total", "skipped")] == 1 and ("rag_ingest_duration_seconds_count",) not in growth

        async def empty():
            await upload(pool, store, doc("IT-FIN-891", body=""), "IT-FIN-891")
            await run_all(pool, make(pool, store, tok))
        assert await grown(empty) == {("pipeline_documents_total", "failed"): 1, ("rag_audit_events_total", "doc_upload"): 1}

        async def idle():
            await run_all(pool, make(pool, store, tok))
        assert await grown(idle) == {}
    with_pool(go)


def test_a_job_that_is_tried_again_is_not_a_finished_job(with_pool, tok):
    async def go(pool):
        store = MemoryOriginalStore()
        await upload(pool, store, doc("IT-FIN-892"), "IT-FIN-892")

        w = make(pool, store, tok, retry_delays_s=(0.01,))
        finish = w._finish

        async def finish_then_lose(conn, job, *ended):  # 게시 트랜잭션이 끝을 적은 뒤 되돌아감
            await finish(conn, job, *ended)
            if ended[0] == "done":
                raise ConnectionError
        w._finish = finish_then_lose

        async def first():
            async with pool.acquire() as conn:
                assert await w.run_once(conn)
        assert not [key for key in await grown(first) if key[0].startswith(("pipeline_", "rag_ingest_duration"))]
        await asyncio.sleep(0.05)

        async def exhausted():
            async with pool.acquire() as conn:
                assert await w.run_once(conn)
        growth = await grown(exhausted)
        assert growth[("pipeline_documents_total", "failed")] == 1 and ("rag_ingest_duration_seconds_count",) not in growth
    with_pool(go)


def test_broken_metrics_do_not_stop_the_worker(with_pool, tok, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("지표가 고장남")
    for kind, names in ((metrics.Counter, ("labels", "inc")), (metrics.Histogram, ("labels", "observe")), (metrics.Gauge, ("set_to_current_time",))):
        for name in names:
            monkeypatch.setattr(kind, name, broken)

    async def go(pool):
        store = MemoryOriginalStore()
        job = await upload(pool, store, doc("IT-FIN-893"), "IT-FIN-893")
        await run_all(pool, make(pool, store, tok))
        assert (await PgIntake(pool).get(job.job_id)).status == "published"
    with_pool(go)


def test_what_the_reconciles_find_is_counted(with_pool, tok, monkeypatch):
    async def leave(conn, doc_id):  # 세션 DB 의 준비 데이터에도 지난 판 청크가 있어 옮기지는 않고 세기만 봄
        return 0, 0
    monkeypatch.setattr(chunk_history, "demote_noncurrent_document_chunks", leave)
    demote = lambda pool: grown(lambda: chunk_history.reconcile_noncurrent_chunks(pool))
    left_behind = ("rag_reconcile_diff_total", "noncurrent_chunks")

    async def go(pool):
        store, archive = MemoryOriginalStore(), MemoryArchiveStore()
        uploader = str(await pool.fetchval("SELECT user_id FROM user_account LIMIT 1"))
        job_id, intake_id = str(uuid.uuid4()), str(uuid.uuid4())
        async with PgIntake(pool).upload_session(job_id) as session:
            await session.reserve(job_id, "IT-FIN-894", uploader=uploader, new_doc=False, trace_id="adm-w",
                                  reservation=Reservation(intake_id, "official_policy", []))
        await pool.execute("UPDATE pipeline_job SET created_at = now() - interval '1 hour' WHERE job_id = $1", uuid.UUID(job_id))
        assert (await grown(lambda: reconcile.reconcile_reservations(pool, store))) == {("rag_reconcile_diff_total", "reservation"): 1}
        assert (await grown(lambda: reconcile.reconcile_reservations(pool, store))) == {}

        for n in range(8):
            await upload(pool, store, doc("IT-FIN-895", body=f"## 제1조\n{n}번째 본문.\n", start=f"20{18 + n}-01-01"), "IT-FIN-895")
        await run_all(pool, make(pool, store, tok))
        await pool.execute(OLD, "IT-FIN-895")
        growth = await grown(lambda: document_archive.reconcile_archives(pool, archive))
        assert growth == {("rag_reconcile_diff_total", "archive"): 1}

        already = (await demote(pool)).get(left_behind, 0)
        await pool.execute("UPDATE document_version SET version_status = 'archived' WHERE version_id ="
                           " (SELECT current_version_id FROM document WHERE doc_id = 'IT-FIN-895')")
        await pool.execute("UPDATE document SET current_version_id = NULL WHERE doc_id = 'IT-FIN-895'")
        assert await demote(pool) == {left_behind: already + 1}
    with_pool(go)


def test_database_counts_follow_the_tables(with_pool, tok, test_dsn):
    async def go(pool):
        store = MemoryOriginalStore()
        reader = await asyncpg.connect(as_pipeline(test_dsn), server_settings={"timezone": "Asia/Seoul"})  # 권한 증분 없이

        async def counts():
            return await worker_metrics.read_counts(reader, stale_minutes=10, period_s=300.0)
        before = await counts()
        assert before["queue"] == {"reserved": 0, "pending": 0, "processing": 0} and before["oldest_pending_s"] == 0
        await upload(pool, store, doc("IT-FIN-896"), "IT-FIN-896")
        await run_all(pool, make(pool, store, tok))
        waiting = await upload(pool, store, doc("IT-FIN-897"), "IT-FIN-897")
        running = await upload(pool, store, doc("IT-FIN-898"), "IT-FIN-898")
        now = await counts()
        assert {k: now[k] for k in ("pending_review", "unverified", "inconsistent")} == {k: before[k] for k in ("pending_review", "unverified", "inconsistent")}

        await pool.execute("UPDATE pipeline_job SET created_at = now() - interval '20 minutes' WHERE job_id = $1", uuid.UUID(waiting.job_id))
        processing = "UPDATE pipeline_job SET job_status = 'processing', locked_at = now() - $2::interval WHERE job_id = $1"
        await pool.execute(processing, uuid.UUID(running.job_id), timedelta(minutes=9))
        now = await counts()
        assert now["queue"] == {"reserved": 0, "pending": 1, "processing": 1} and 1200 <= now["oldest_pending_s"] < 1260 and now["stuck"] == 0
        await pool.execute(processing, uuid.UUID(running.job_id), timedelta(minutes=11))
        assert (await counts())["stuck"] == 1

        mine = "WHERE doc_id = 'IT-FIN-896'"
        await pool.execute(f"UPDATE document SET is_admin_review_needed = TRUE, review_reason = 'manual_review' {mine}")
        assert (await counts())["pending_review"] == before["pending_review"] + 1
        published = "UPDATE document_version SET created_at = $1::date::timestamptz WHERE doc_id = 'IT-FIN-896'"
        due = today_kst() - timedelta(days=200)  # 기본 주기 6개월
        await pool.execute(published, due)
        assert (await counts())["unverified"] == before["unverified"] + 1
        await pool.execute(published, today_kst() - timedelta(days=170))
        assert (await counts())["unverified"] == before["unverified"]

        async with pool.acquire() as conn:
            for damage in (f"DELETE FROM chunk {mine}", f"UPDATE document_version SET version_status = 'archived' {mine}"):
                change = conn.transaction()  # 이 손상은 커밋하지 않고 같은 연결로 읽은 뒤 되돌림
                await change.start()
                await conn.execute(damage)
                assert (await worker_metrics.read_counts(conn, stale_minutes=10, period_s=300.0))["inconsistent"] == before["inconsistent"] + 1
                await change.rollback()
            inconsistent = lambda period: worker_metrics.read_counts(conn, stale_minutes=10, period_s=period)
            base = {period: (await inconsistent(period))["inconsistent"] for period in (300.0, -1.0)}  # 준비 데이터에 남은 지난 판 청크
            change = conn.transaction()  # 내린 문서의 청크: 대조 주기 안이면 아직 정상, 넘기면 어긋남
            await change.start()
            await conn.execute(f"UPDATE document_version SET version_status = 'archived' {mine}")
            await conn.execute(f"UPDATE document SET current_version_id = NULL {mine}")
            for period, more in ((300.0, 0), (-1.0, 1)):
                assert (await inconsistent(period))["inconsistent"] == base[period] + more
            await change.rollback()

        await pool.execute("INSERT INTO pipeline_checkpoint (pipeline_name, last_processed_at) VALUES ('retag', now() - interval '1 hour'),"
                           " ('external-pack:abc', now() - interval '2 hours') ON CONFLICT (pipeline_name) DO UPDATE SET last_processed_at = EXCLUDED.last_processed_at")
        ages = (await counts())["checkpoint_age_s"]
        assert 3600 <= ages["retag"] < 3660 and ages["other"] <= 7260 and set(ages) <= {"retag", "dictionary-applied", "other"}
        await pool.execute("DELETE FROM pipeline_checkpoint WHERE pipeline_name IN ('retag', 'external-pack:abc')")
        await pool.execute("DELETE FROM pipeline_job")
        await reader.close()
    with_pool(go)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def worker_env(monkeypatch, test_dsn):
    port = free_port()
    for name, value in {"DATABASE_URL": as_pipeline(test_dsn), "RAW_BUCKET": "raw", "EMBED_TOKENIZER_PATH": real_tokenizer_path(),
                        "WORKER_METRICS_PORT": str(port), "RECONCILE_PERIOD_S": "0.2", "WORKER_POLL_S": "0.05"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(worker, "build_archive_store", lambda cfg: None)
    monkeypatch.setattr(worker, "load_embedder", lambda cfg: (worker_tokenizer(), CountingEmbedder()))
    return port


def worker_tokenizer():
    from rag_shared.embed_tokens import load_tokenizer
    return load_tokenizer(real_tokenizer_path())


async def page(port: int) -> str:
    async with httpx.AsyncClient(trust_env=False) as client:
        return (await client.get(f"http://127.0.0.1:{port}/metrics")).text


async def until(port: int, wanted) -> str:
    async with asyncio.timeout(15):
        while True:
            try:
                if wanted(text := await page(port)):
                    return text
            except httpx.ConnectError:
                pass
            await asyncio.sleep(0.05)


def test_the_running_worker_answers_on_its_port(worker_env, with_pool, monkeypatch, caplog):
    store = MemoryOriginalStore()
    monkeypatch.setattr(worker, "build_original_store", lambda *args, **kwargs: store)

    async def go(pool):
        running = asyncio.create_task(worker.main())
        text = await until(worker_env, lambda text: 'rag_ingest_queue_items{status="pending"} 0.0' in text)
        job = await upload(pool, store, doc("IT-FIN-899"), "IT-FIN-899")
        done = lambda text: re.search(r'pipeline_documents_total\{outcome="done"\} (\S+)', text)[1]
        text = await until(worker_env, lambda now, first=done(text): done(now) != first)
        names = {re.sub(r"_(bucket|sum|count)$", "", line.split("{")[0].split(" ")[0]) for line in text.splitlines() if line[0] != "#"}
        assert {"rag_documents_unverified_items", "rag_documents_consistency_errors", "rag_audit_events_total"} <= names
        assert not {n for n in names if n.startswith(("http_", "rag_search", "rag_qa", "python_", "process_"))}
        assert job.job_id not in text and "IT-FIN" not in text

        async def cannot(*args, **kwargs):
            raise OSError
        monkeypatch.setattr(worker_metrics, "read_counts", cannot)
        text = await until(worker_env, lambda text: "rag_ingest_queue_items" not in text)
        assert "pipeline_documents_total" in text
        assert {r.code for r in caplog.records if getattr(r, "event", None) == "metrics.unavailable"} == {"OSError"}
        assert not running.done()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    with_pool(go)


def test_a_taken_port_does_not_stop_the_worker(worker_env, with_pool, monkeypatch, caplog):
    store = MemoryOriginalStore()
    monkeypatch.setattr(worker, "build_original_store", lambda *args, **kwargs: store)

    async def go(pool):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", worker_env))
            taken.listen()
            running = asyncio.create_task(worker.main())
            job = await upload(pool, store, doc("IT-FIN-889"), "IT-FIN-889")
            async with asyncio.timeout(15):
                while (await PgIntake(pool).get(job.job_id)).status != "published":
                    await asyncio.sleep(0.05)
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        assert [r.code for r in caplog.records if getattr(r, "event", None) == "metrics.unavailable"] == ["OSError"]
    with_pool(go)
