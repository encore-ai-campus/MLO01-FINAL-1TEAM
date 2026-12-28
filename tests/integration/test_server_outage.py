"""작업이 쓰는 서버가 재시도 간격을 다 더한 것보다 오래 꺼져도 올린 문서를 잃지 않음. 실제 `rag_pipeline` 권한과 RustFS, 꺼진 서버는 닫힌 포트."""
import asyncio
import os
import socket
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

import boto3
import openai
import pytest
from botocore.config import Config
from convert_files import lines, pdf
from formats_common import FIRST
from reading_server import reading_server
from test_api_rate_limits import isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_original_reconcile import DOWN as TAKEN_DOWN
from test_original_reconcile import UP, on_s3  # noqa: F401  (고정물)
from test_pipeline_management import DOC, PURGE, archived_fixture, buckets, enqueue, outcome, prepare, shift_to_middle
from test_pipeline_worker import CountingEmbedder
from test_scan_upload import MIXED, reader_of, scan_setting
from test_upload_convert import MD, on_site, tokenizer  # noqa: F401  (고정물)

from rag_pipeline.storage import ArchiveStore, OriginalStore, S3Storage
from rag_shared.embedding import OpenAIEmbeddingClient

JOB = "SELECT job_status, attempt_count, next_run_at - now() AS wait FROM pipeline_job WHERE job_id = $1"
DUE = "UPDATE pipeline_job SET next_run_at = now()"
TEXT_PDF = pdf(lines(f"제1조(정산) {FIRST}"))
OFF = openai.APIConnectionError(request=None)


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def dead_s3(port: int | None = None):
    return boto3.client("s3", endpoint_url=f"http://127.0.0.1:{port or closed_port()}", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x",
                        config=Config(retries={"total_max_attempts": 1}, connect_timeout=1, read_timeout=1))


class Silent(CountingEmbedder):
    """붙기는 되고 답이 없는 임베딩 서버. 접속 거절과 달리 물을 때마다 상한까지 기다림."""
    def __init__(self, port: int):
        super().__init__()
        self.embed_passages = OpenAIEmbeddingClient(f"http://127.0.0.1:{port}/v1", "m", 1.0).embed_passages


def codes(caplog) -> list[str]:
    return [r.code for r in caplog.records if getattr(r, "event", None) == "worker.retry"]


def read_count(store) -> list:
    """원본을 받은 일."""
    seen, real = [], store.read_version

    def read(*args):
        seen.append(args)
        return real(*args)
    store.read_version = read
    return seen


async def stays(owner, run, job_id, times=5) -> None:
    """서버가 꺼진 채 `times` 번 다시 봐도 횟수는 1 그대로이고, 다음은 마지막 간격(5분) 뒤."""
    for _ in range(times):
        await owner.execute(DUE)
        await run()
        status, count, wait = await owner.fetchrow(JOB, job_id)
        assert (status, count) == ("pending", 1) and timedelta(seconds=290) < wait <= timedelta(seconds=300)


@pytest.mark.parametrize("server, first, later", [
    ("embed", "TEMP:EMBED_CONNECT", "TEMP:EMBED_DOWN"), ("store", "TEMP:STORE_READ", "TEMP:STORE_DOWN"),
    ("reader", "TEMP:TEXT_READING_UNREACHABLE", "TEMP:TEXT_READING_DOWN")])
def test_an_upload_waits_for_its_server_and_is_published(on_site, caplog, server, first, later):  # noqa: F811
    async def go(s):
        name, data = ("규정.pdf", MIXED) if server == "reader" else ("규정.md", MD.format("첫").encode())
        got = await s.accepted(name, data, "company_admin")
        with reading_server() as reading:
            closed = reader_of(reading)
        w = s.worker(text_reader=closed)
        live, reads = w.original_store, read_count(w.original_store)
        if server == "embed":
            w.embedder.fail_passages = OFF
        if server == "store":
            w.original_store = OriginalStore(S3Storage(dead_s3(), s.raw))
        await s.run(w=w)
        before = len(reads)
        await stays(s.owner, lambda: s.run(w=w), uuid.UUID(got["job_id"]))
        assert len(reads) - before == (5 if server == "reader" else 0)  # 꺼진 동안 원본을 다시 받지 않음. 스캔한 쪽이 있는지는 받아 보아야 앎
        assert codes(caplog) == [first] + [later] * 5
        with reading_server() as reading:
            reading.says("제1조(목적) 여비를 정한다.", top=600)
            w.original_store, w.embedder.fail_passages, w.text_reader = live, None, reader_of(reading)
            await s.owner.execute(DUE)
            await s.run(w=w)
            await w.text_reader.close()
        await closed.close()
        assert (await s.result(got["job_id"]))["outcome"] == "done"
        assert (await s.version(got["doc_id"]))["version_status"] == ("pending_review" if server == "reader" else "active")
    on_site(go)


def test_a_document_that_alone_fails_on_a_living_server_still_ends(on_site, caplog):  # noqa: F811
    class Picky(CountingEmbedder):
        def embed_passages(self, texts):
            if any("규정이다" in text for text in texts):
                raise openai.APITimeoutError(request=None)
            return super().embed_passages(texts)

    async def go(s):
        got = await s.accepted("규정.md", MD.format("첫").encode(), "company_admin")
        w = s.worker()
        w.embedder = Picky()
        for _ in range(4):
            await s.owner.execute(DUE)
            await s.run(w=w)
        ended = await s.result(got["job_id"])
        assert (ended["result_code"], ended["attempt_count"]) == ("TEMP:RETRY_EXHAUSTED:TEMP:EMBED_TIMEOUT", 3)
        assert codes(caplog) == ["TEMP:EMBED_TIMEOUT"] * 3
    on_site(go)


@pytest.mark.parametrize("name, data, setting, result", [
    ("규정.pdf", TEXT_PDF, {}, "done"), ("규정.pdf", MIXED, {}, None), ("규정.pdf", MIXED, {"enabled": False}, "done"),
    ("규정.md", MD.format("첫").encode(), {}, "done")], ids=["text", "scan", "scan turned off", "markdown"])
def test_only_a_document_with_a_scanned_page_waits_for_the_reading_server(on_site, name, data, setting, result):  # noqa: F811
    """임베딩이 끊겨 한 번 실패한 뒤, 임베딩은 살아나고 글자 읽기 서버는 꺼져 있음."""
    async def go(s):
        await scan_setting(s, **setting)
        got = await s.accepted(name, data, "company_admin")
        with reading_server() as reading:
            closed = reader_of(reading)
        w = s.worker(text_reader=closed)
        w.embedder.fail_passages = OFF
        await s.run(w=w)
        w.embedder.fail_passages = None
        await s.owner.execute(DUE)
        await s.run(w=w)
        ended = await s.result(got["job_id"])
        assert (ended and ended["outcome"]) == result
        assert result or tuple(await s.owner.fetchrow(JOB, uuid.UUID(got["job_id"])))[:2] == ("pending", 1)
        await closed.close()
    on_site(go)


def test_an_approval_goes_on_while_the_servers_are_off(on_site):  # noqa: F811
    async def go(s):
        got = await s.accepted("규정.pdf", TEXT_PDF, "admin")
        await s.run()
        version = await s.version(got["doc_id"])
        assert version["version_status"] == "pending_review"
        assert (await s.call("POST", f"/{got['doc_id']}/versions/{version['version_id']}/approve", "fin", json={})).status_code == 202
        await s.owner.execute("UPDATE pipeline_job SET attempt_count = 1")  # DB 가 끊겨 한 번 실패한 승인
        w = s.worker(archive_store=ArchiveStore(S3Storage(dead_s3(), "archive")))
        w.original_store, w.embedder.fail_passages = OriginalStore(S3Storage(dead_s3(), s.raw)), OFF
        await s.run(w=w)
        assert (await s.version(got["doc_id"]))["version_status"] == "active"
    on_site(go)


def test_a_rollback_from_the_archive_waits_for_both_servers(tokenizer, caplog):  # noqa: F811
    async def go(s3, raw):
        bucket = await buckets(s3, raw)
        async with isolated_db() as db, role_pool(db, "rag_pipeline", max_size=2) as pool, role_pool(db, "rag_app") as app, role_pool(db, "rag_batch") as batch:
            await prepare(db.owner)
            w, rows, originals = await archived_fixture(db.owner, pool, s3, raw, bucket, tokenizer)
            low = rows["v1.0"]["version_id"]
            assert await batch.fetchval(PURGE, DOC) == len(originals[low])  # 조각이 보관본에만 있음
            await shift_to_middle(db.owner, rows)
            job = await enqueue(db.owner, app, low, "rollback")
            live = w.archive_store

            async def run():
                async with pool.acquire() as conn:
                    assert await w.run_once(conn)
            w.embedder.fail_passages = OFF
            await run()
            await stays(db.owner, run, job, 2)
            w.archive_store = ArchiveStore(S3Storage(dead_s3(), bucket))
            await stays(db.owner, run, job, 2)
            assert codes(caplog) == ["TEMP:EMBED_CONNECT", *["TEMP:EMBED_DOWN"] * 2, *["TEMP:STORE_DOWN"] * 2]
            w.archive_store, w.embedder.fail_passages = live, None
            await db.owner.execute(DUE)
            await run()
            assert (await outcome(db.owner, job))["outcome"] == "done"
    with rustfs() as fixture:
        asyncio.run(go(*fixture))


def test_a_removal_waits_for_the_original_store(on_s3, caplog):  # noqa: F811
    async def go(c):
        doc_id, *_ = await c.some(3)
        c.remove(doc_id)
        await c.setting()
        await c.cycle()
        live, c.store = c.store, OriginalStore(S3Storage(dead_s3(), c.s.raw))
        await c.work()
        job = await c.owner.fetchval("SELECT job_id FROM pipeline_job")
        await stays(c.owner, c.work, job)
        assert codes(caplog) == ["TEMP:STORE_READ"] + ["TEMP:STORE_DOWN"] * 5 and await c.state(doc_id) == UP
        c.store = live
        await c.owner.execute(DUE)
        await c.work()
        assert await c.state(doc_id) == TAKEN_DOWN
    on_s3(go)


async def worker_dsn(s) -> str:
    dsn = urlsplit(os.environ["RAG_TEST_DATABASE_URL"])
    return dsn._replace(netloc=f"rag_pipeline@{dsn.hostname}:{dsn.port}", path="/" + await s.owner.fetchval("SELECT current_database()")).geturl()


@pytest.mark.parametrize("server, waiting", [("embed", 12), ("store", 24)])
def test_waiting_jobs_on_a_silent_server_do_not_hold_up_the_others(on_site, server, waiting):  # noqa: F811
    """한 번 실패한 작업이 다시 할 때마다 상한(1초)까지 기다리고, 한 바퀴 도는 사이 처음 것이 또 돌아옴(간격 5초). 시간은 기본값(30초 · 5분)보다 짧게."""
    async def go(s):
        dsn = await worker_dsn(s)
        got = await s.accepted("승인할 규정.md", MD.format("영").encode(), "admin", title="승인할 규정")
        await s.run()
        version = await s.version(got["doc_id"])
        for n in range(waiting):
            await s.accepted("규정.md", MD.format(n).encode(), "company_admin", title=f"기다리는 규정 {n}")
        await s.owner.execute("UPDATE pipeline_job SET attempt_count = 1")
        stop, loops = asyncio.Event(), []
        with socket.create_server(("127.0.0.1", 0), backlog=200) as silent:
            port = silent.getsockname()[1]
            for _ in range(2):  # 워커 수의 기본값. 임베딩 몫은 하나
                w = s.worker(retry_delays_s=(5,), poll_s=0.05, original_io_timeout_s=1)
                if server == "embed":
                    w.embedder = Silent(port)
                else:
                    w.original_store = OriginalStore(S3Storage(dead_s3(port), s.raw))
                loops.append(asyncio.create_task(w.loop(dsn, stop)))
            await asyncio.sleep(1)
            fresh = await s.accepted("새 규정.md", MD.format("새").encode(), "company_admin", title="새 규정")
            assert (await s.call("POST", f"/{got['doc_id']}/versions/{version['version_id']}/approve", "fin", json={})).status_code == 202
            try:
                async with asyncio.timeout(20):
                    while (await s.version(got["doc_id"]))["version_status"] != "active" or not (await s.owner.fetchrow(JOB, uuid.UUID(fresh["job_id"])))["attempt_count"]:
                        await asyncio.sleep(0.05)
            finally:
                for task in loops:
                    task.cancel()
                await asyncio.gather(*loops, return_exceptions=True)
        assert await s.owner.fetchval("SELECT count(*) FROM pipeline_job WHERE attempt_count = 1 AND job_status IN ('pending', 'processing')") == waiting + 1
    on_site(go)


def test_an_approval_left_by_a_dead_worker_is_taken_over_by_a_worker_that_never_rests(on_site):  # noqa: F811
    """승인을 처리하다 죽은 워커 대신 새로 뜬 워커. 답 없는 서버를 기다리는 문서가 많아 할 일이 없는 때가 오지 않음."""
    async def go(s):
        got = await s.accepted("승인할 규정.md", MD.format("영").encode(), "admin", title="승인할 규정")
        await s.run()
        version = await s.version(got["doc_id"])
        for n in range(20):
            await s.accepted("규정.md", MD.format(n).encode(), "company_admin", title=f"기다리는 규정 {n}")
        await s.owner.execute("UPDATE pipeline_job SET attempt_count = 1")
        assert (await s.call("POST", f"/{got['doc_id']}/versions/{version['version_id']}/approve", "fin", json={})).status_code == 202
        await s.owner.execute("UPDATE pipeline_job SET job_status = 'processing', locked_at = now(), locked_by = 'dead' WHERE job_type = 'restore'")  # 주인 세션이 없음
        dsn, loops = await worker_dsn(s), []
        with socket.create_server(("127.0.0.1", 0), backlog=200) as silent:
            for _ in range(2):
                w = s.worker(retry_delays_s=(5,), poll_s=0.05)
                w.embedder = Silent(silent.getsockname()[1])
                loops.append(asyncio.create_task(w.loop(dsn, asyncio.Event())))
            try:
                async with asyncio.timeout(20):
                    while (await s.version(got["doc_id"]))["version_status"] != "active":
                        await asyncio.sleep(0.05)
            finally:
                for task in loops:
                    task.cancel()
                await asyncio.gather(*loops, return_exceptions=True)
    on_site(go)


def test_a_worker_that_cannot_take_over_still_works(on_site, caplog):  # noqa: F811
    async def go(s):
        got = await s.accepted("규정.md", MD.format("첫").encode(), "company_admin")
        w = s.worker(poll_s=0.05)

        async def fails():
            raise ValueError("이어받지 못함")
        w.take_over = fails
        running = asyncio.create_task(w.loop(await worker_dsn(s), asyncio.Event()))
        try:
            async with asyncio.timeout(20):
                while await s.result(got["job_id"]) is None:
                    await asyncio.sleep(0.05)
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        assert (await s.result(got["job_id"]))["outcome"] == "done"
        assert "worker.error" in {getattr(r, "event", None) for r in caplog.records}
    on_site(go)


def test_a_scan_waits_while_only_the_model_behind_the_reading_server_is_off(on_site, caplog):  # noqa: F811
    """글자 읽기 서버는 떠 있고(`/health` 는 200) 뒤의 모델 서버가 꺼져 읽기만 500."""
    async def go(s):
        got = await s.accepted("규정.pdf", MIXED, "company_admin")
        with reading_server() as reading:
            reading.status = 500
            w = s.worker(text_reader=reader_of(reading))
            await s.run(w=w)
            await stays(s.owner, lambda: s.run(w=w), uuid.UUID(got["job_id"]))
            assert codes(caplog) == ["TEMP:TEXT_READING_SERVER_ERROR"] + ["TEMP:TEXT_READING_DOWN"] * 5
            reading.status = 200
            reading.says("제1조(목적) 여비를 정한다.", top=600)
            await s.owner.execute(DUE)
            await s.run(w=w)
            await w.text_reader.close()
        assert (await s.version(got["doc_id"]))["version_status"] == "pending_review"
    on_site(go)


@pytest.mark.parametrize("actor, ends", [("company_admin", "active"), ("admin", "pending_review")])
def test_a_newer_upload_does_not_wait_for_a_scan_that_waits(on_site, actor, ends):  # noqa: F811
    """글자 읽기 서버가 꺼진 동안 같은 문서를 글로 다시 올림. 스캔본은 다음에 볼 때 더 새 판이 있어 건너뛰고, 남은 승인을 막지 않음."""
    async def go(s):
        doc_id = (await s.accepted("규정.md", MD.format("첫").encode(), "company_admin"))["doc_id"]
        await s.run()
        with reading_server() as reading:
            closed = reader_of(reading)
        w = s.worker(text_reader=closed)
        scan = await s.accepted("규정.pdf", MIXED, "company_admin", mode="new_version", doc_id=doc_id)
        await s.run(w=w)
        text = await s.accepted("규정.md", MD.format("둘").encode(), actor, mode="new_version", doc_id=doc_id)
        await s.run(w=w)
        assert (await s.result(text["job_id"]))["outcome"] == "done" and (await s.version(doc_id))["version_status"] == ends
        assert (await s.status(scan["job_id"], "company_admin"))["status"] == "accepted"
        if ends == "pending_review":
            version = (await s.version(doc_id))["version_id"]
            assert (await s.call("POST", f"/{doc_id}/versions/{version}/approve", "fin", json={})).status_code == 202
        audits = await s.owner.fetchval("SELECT count(*) FROM auth_audit_log")
        await s.owner.execute(DUE)
        await s.run(w=w)  # 서버는 아직 꺼져 있음
        ended = await s.status(scan["job_id"], "company_admin")
        assert (await s.result(scan["job_id"]))["result_code"] == "SKIP:SUPERSEDED" and ended["status"] == "skipped"
        assert await s.owner.fetchval("SELECT count(*) FROM auth_audit_log") == audits
        if ends == "pending_review":
            await s.run(w=w)
        newest = await s.version(doc_id)
        assert newest["version_status"] == "active" and "둘번째" in newest["raw_markdown"]
        assert await s.owner.fetchval("SELECT count(*) FROM document_version WHERE doc_id = $1", doc_id) == 2
        await closed.close()
    on_site(go)


def test_a_scan_that_waited_is_read_when_the_newer_upload_failed(on_site):  # noqa: F811
    async def go(s):
        with reading_server() as reading:
            closed = reader_of(reading)
        w = s.worker(text_reader=closed)
        doc_id = (await s.accepted("규정.md", MD.format("첫").encode(), "company_admin"))["doc_id"]
        await s.run(w=w)
        scan = await s.accepted("규정.pdf", MIXED, "company_admin", mode="new_version", doc_id=doc_id)
        await s.run(w=w)
        empty = await s.accepted("규정.md", b"\n", "company_admin", mode="new_version", doc_id=doc_id)
        await s.run(w=w)
        assert (await s.result(empty["job_id"]))["outcome"] == "failed"
        with reading_server() as reading:
            reading.says("제1조(목적) 여비를 정한다.", top=600)
            w.text_reader = reader_of(reading)
            await s.owner.execute(DUE)
            await s.run(w=w)
            await w.text_reader.close()
        assert (await s.result(scan["job_id"]))["outcome"] == "done" and (await s.version(doc_id))["version_status"] == "pending_review"
        await closed.close()
    on_site(go)
