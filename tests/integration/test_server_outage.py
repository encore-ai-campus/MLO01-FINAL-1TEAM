"""작업이 쓰는 서버가 재시도 간격을 다 더한 것보다 오래 꺼져도 올린 문서를 잃지 않고, 살아나면 바로 이어서 함. 실제 `rag_pipeline` 권한과 RustFS, 꺼진 서버는 닫힌 포트."""
import asyncio
import os
import socket
import time
import uuid
from datetime import timedelta
from functools import partial
from urllib.parse import urlsplit

import boto3
import openai
import pytest
from botocore.config import Config
from convert_files import lines, pdf
from engine_server import ask_now, engines, until, watched
from formats_common import FILES, FIRST
from reading_server import reading_server
from test_api_rate_limits import isolated_db, role_pool
from test_ingest_reservation_recovery import rustfs
from test_original_reconcile import DOWN as TAKEN_DOWN
from test_original_reconcile import UP, on_s3  # noqa: F401  (고정물)
from test_pipeline_management import DOC, PURGE, archived_fixture, buckets, enqueue, outcome, prepare, shift_to_middle
from test_pipeline_worker import CountingEmbedder
from test_scan_upload import MIXED, SCANNED, reader_of, scan_setting
from test_upload_convert import MD, on_site, tokenizer  # noqa: F401  (고정물)

from rag_pipeline import server_check
from rag_pipeline.config import Config as PipeConfig
from rag_pipeline.server_check import ARCHIVE, ORIGINAL, JobServers, briefly, store_probe
from rag_pipeline.storage import ArchiveStore, OriginalStore, S3Storage, build_original_store
from rag_shared import server_state
from rag_shared.embedding import OpenAIEmbeddingClient
from rag_shared.engine_health import EMBEDDING, TEXT_READING, Engines
from rag_shared.server_state import Probe

JOB = "SELECT job_status, attempt_count, next_run_at - now() AS wait FROM pipeline_job WHERE job_id = $1"
DUE = "UPDATE pipeline_job SET next_run_at = now()"
TEXT_PDF = pdf(lines(f"제1조(정산) {FIRST}"))
OFF = openai.APIConnectionError(request=None)


class Switches(JobServers):
    """시험이 켜고 끄는 서버의 상태."""
    def __init__(self) -> None:
        super().__init__()
        self.off: set[str] = set()  # 꺼졌지만 아직 모를 수 있음
        for name in (ORIGINAL, ARCHIVE, EMBEDDING, TEXT_READING):
            self.states.add(name, Probe(partial(self._ask, name)))

    async def _ask(self, name: str) -> None:
        if name in self.off:
            raise ConnectionRefusedError

    async def known(self, *off: str) -> None:
        """이것들만 꺼져 있고, 뒤에서 물어 이미 앎."""
        self.off = set(off)
        for state in self.states.values():
            await ask_now(state)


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


@pytest.mark.parametrize("server, code", [
    (EMBEDDING, ("TEMP:EMBED_CONNECT", "TEMP:EMBED_DOWN")), (ORIGINAL, ("TEMP:STORE_READ", "TEMP:STORE_DOWN")),
    (TEXT_READING, ("TEMP:TEXT_READING_UNREACHABLE", "TEMP:TEXT_READING_DOWN"))])
def test_an_upload_waits_for_its_server_and_is_published(on_site, caplog, server, code):  # noqa: F811
    """처음에는 서버가 꺼진 것을 모른 채 보냈다가 실패함. 살아나면 누가 때를 당기지 않아도 이어서 함."""
    async def go(s):
        name, data = ("규정.pdf", MIXED) if server == TEXT_READING else ("규정.md", MD.format("첫").encode())
        got = await s.accepted(name, data, "company_admin")
        with reading_server() as reading:
            closed = reader_of(reading)
        servers = Switches()
        w = s.worker(text_reader=closed, servers=servers)
        closed.server = servers.states[TEXT_READING]
        live, reads = w.original_store, read_count(w.original_store)
        servers.off = {server}
        if server == EMBEDDING:
            w.embedder.fail_passages = OFF
        if server == ORIGINAL:
            w.original_store = OriginalStore(S3Storage(dead_s3(), s.raw))
        await s.run(w=w)
        await servers.known(server)
        before = len(reads)
        await stays(s.owner, lambda: s.run(w=w), uuid.UUID(got["job_id"]))
        assert len(reads) - before == (5 if server == TEXT_READING else 0)  # 꺼진 동안 원본을 다시 받지 않음. 스캔한 쪽이 있는지는 받아 보아야 앎
        assert codes(caplog) == [code[0]] + [code[1]] * 5
        with reading_server() as reading:
            reading.says("제1조(목적) 여비를 정한다.", top=600)
            w.original_store, w.embedder.fail_passages, w.text_reader = live, None, reader_of(reading)
            await servers.known()
            await s.run(w=w)
            await w.text_reader.close()
        await closed.close()
        assert (await s.result(got["job_id"]))["outcome"] == "done" and not any(servers.waiting.values())
        assert (await s.version(got["doc_id"]))["version_status"] == ("pending_review" if server == TEXT_READING else "active")
    on_site(go)


def test_only_the_jobs_that_waited_for_the_server_are_woken(on_site):  # noqa: F811
    """살아 있는 서버에서 그 문서만 실패한 작업은 제 간격을 지킴."""
    async def go(s):
        servers = Switches()
        w = s.worker(servers=servers)
        w.embedder.fail_passages = OFF
        failed = await s.accepted("규정.md", MD.format("첫").encode(), "company_admin", title="따로 실패")
        await s.run(w=w)
        await servers.known(EMBEDDING)
        waited = await s.accepted("규정.md", MD.format("둘").encode(), "company_admin", title="기다림")
        await s.run(w=w)
        w.embedder.fail_passages = None
        await servers.known()
        await s.run(w=w)
        assert (await s.result(waited["job_id"]))["outcome"] == "done" and await s.result(failed["job_id"]) is None
        async with s.pipe_pool.acquire() as conn:
            assert not await w.run_once(conn)
        assert tuple(await s.owner.fetchrow(JOB, uuid.UUID(failed["job_id"])))[:2] == ("pending", 1)
    on_site(go)


def test_a_document_that_alone_fails_on_a_living_server_still_ends(on_site, caplog):  # noqa: F811
    class Picky(CountingEmbedder):
        def embed_passages(self, texts):
            if any("규정이다" in text for text in texts):
                raise openai.APITimeoutError(request=None)
            return super().embed_passages(texts)

    async def go(s):
        got = await s.accepted("규정.md", MD.format("첫").encode(), "company_admin")
        w = s.worker(servers=Switches())
        w.embedder = Picky()
        for _ in range(5):
            await s.owner.execute(DUE)
            await s.run(w=w)
        ended = await s.result(got["job_id"])
        assert (ended["result_code"], ended["attempt_count"]) == ("TEMP:RETRY_EXHAUSTED:TEMP:EMBED_TIMEOUT", 4)
        assert codes(caplog) == ["TEMP:EMBED_TIMEOUT"] * 4
    on_site(go)


@pytest.mark.parametrize("name, data, setting, result", [
    ("규정.pdf", TEXT_PDF, {}, "done"), ("규정.pdf", MIXED, {}, None), ("규정.pdf", MIXED, {"enabled": False}, "done"),
    ("규정.md", MD.format("첫").encode(), {}, "done")], ids=["text", "scan", "scan turned off", "markdown"])
def test_only_a_document_with_a_scanned_page_waits_for_the_reading_server(on_site, name, data, setting, result):  # noqa: F811
    async def go(s):
        await scan_setting(s, **setting)
        got = await s.accepted(name, data, "company_admin")
        with reading_server() as reading:
            closed = reader_of(reading)
        servers = Switches()
        w = s.worker(text_reader=closed, servers=servers)
        closed.server = servers.states[TEXT_READING]
        await servers.known(TEXT_READING)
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
        servers = Switches()
        await servers.known(ORIGINAL, ARCHIVE, EMBEDDING, TEXT_READING)
        w = s.worker(servers=servers, archive_store=ArchiveStore(S3Storage(dead_s3(), "archive")))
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
            w.servers = servers = Switches()
            w.embedder.fail_passages, servers.off = OFF, {EMBEDDING}
            await run()
            await servers.known(EMBEDDING)
            await stays(db.owner, run, job, 2)
            w.archive_store = ArchiveStore(S3Storage(dead_s3(), bucket))
            await servers.known(ARCHIVE)
            await stays(db.owner, run, job, 2)
            assert codes(caplog) == ["TEMP:EMBED_CONNECT", *["TEMP:EMBED_DOWN"] * 2, *["TEMP:STORE_DOWN"] * 2]
            w.archive_store, w.embedder.fail_passages = live, None
            await servers.known()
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
        c.servers = Switches()
        c.servers.off = {ORIGINAL}
        live, c.store = c.store, OriginalStore(S3Storage(dead_s3(), c.s.raw))
        await c.work()
        await c.servers.known(ORIGINAL)
        job = await c.owner.fetchval("SELECT job_id FROM pipeline_job")
        await stays(c.owner, c.work, job)
        assert codes(caplog) == ["TEMP:STORE_READ"] + ["TEMP:STORE_DOWN"] * 5 and await c.state(doc_id) == UP
        c.store = live
        await c.servers.known()
        await c.work()
        assert await c.state(doc_id) == TAKEN_DOWN
    on_s3(go)


async def worker_dsn(s) -> str:
    dsn = urlsplit(os.environ["RAG_TEST_DATABASE_URL"])
    return dsn._replace(netloc=f"rag_pipeline@{dsn.hostname}:{dsn.port}", path="/" + await s.owner.fetchval("SELECT current_database()")).geturl()


@pytest.mark.parametrize("server", [EMBEDDING, ORIGINAL])
def test_waiting_jobs_on_a_silent_server_do_not_hold_up_the_others_and_go_on_when_it_is_back(on_site, monkeypatch, server):  # noqa: F811
    """붙기는 되고 답이 없는 서버. 실제로 묻는 길(상태 주소 · 저장소)과 워커 둘의 상주 루프. 묻는 간격만 5초에서 0.2초로 줄임."""
    monkeypatch.setattr(server_state, "EVERY_S", 0.2)
    monkeypatch.setattr(server_state, "LIMIT_S", 1.0)
    for name, value in (("STORE_EVERY_S", 0.2), ("STORE_ANSWER_S", 1.0), ("STORE_LIMIT_S", 0.5)):
        monkeypatch.setattr(server_check, name, value)
    count = 12

    async def go(s):
        dsn = await worker_dsn(s)
        got = await s.accepted("승인할 규정.md", MD.format("영").encode(), "admin", title="승인할 규정")
        await s.run()
        version = await s.version(got["doc_id"])
        async with engines() as (engine,):
            servers, live = JobServers(), OriginalStore(S3Storage(s.s3, s.raw))
            cfg = PipeConfig(dsn, s.raw, engine.url())
            monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
            if server == EMBEDDING:
                servers.states.add(EMBEDDING, *Engines().probes([engine.url("/v1/models")]))
            else:
                servers.states.add(ORIGINAL, store_probe(build_original_store(briefly(cfg), max_attempts=1)))
            engine.silent = True
            async with watched(servers.states):
                waiting = [await s.accepted("규정.md", MD.format(n).encode(), "company_admin", title=f"기다리는 규정 {n}") for n in range(count)]
                stop, loops = asyncio.Event(), []
                workers = [s.worker(poll_s=0.05, servers=servers) for _ in range(2)]
                for w in workers:
                    if server == EMBEDDING:
                        w.embedder = Silent(engine.port)
                    else:
                        w.original_store = OriginalStore(S3Storage(dead_s3(engine.port), s.raw))
                    loops.append(asyncio.create_task(w.loop(dsn, stop)))
                try:
                    async with asyncio.timeout(20):
                        while len(servers.waiting[server]) < count:
                            await asyncio.sleep(0.05)
                    assert (await s.call("POST", f"/{got['doc_id']}/versions/{version['version_id']}/approve", "fin", json={})).status_code == 202
                    async with asyncio.timeout(5):
                        while (await s.version(got["doc_id"]))["version_status"] != "active":
                            await asyncio.sleep(0.05)
                    assert await s.owner.fetchval("SELECT count(*) FROM pipeline_job WHERE attempt_count = 1 AND job_status = 'pending'") == count
                    engine.silent = False
                    for w in workers:
                        w.embedder, w.original_store = CountingEmbedder(), live
                    async with asyncio.timeout(10):
                        while await s.owner.fetchval("SELECT count(*) FROM pipeline_job"):
                            await asyncio.sleep(0.05)
                finally:
                    for task in loops:
                        task.cancel()
                    await asyncio.gather(*loops, return_exceptions=True)
            assert engine.paths() <= {"/v1/models", "/v1/embeddings"} or server == ORIGINAL
        assert [(await s.result(job["job_id"]))["outcome"] for job in waiting] == ["done"] * count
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
                w = s.worker(retry_delays_s=(5,) * 9, poll_s=0.05)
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
    """글자 읽기 서버의 앞단은 떠 있고(`/health` 는 200) 뒤의 엔진이 꺼져 읽기만 500."""
    async def go(s):
        got = await s.accepted("규정.pdf", MIXED, "company_admin")
        async with engines(2) as (front, behind):
            servers = JobServers()
            servers.states.add(TEXT_READING, *Engines().probes([front.url("/health"), behind.url("/health")]))
            with reading_server() as reading:
                reading.status, behind.status = 500, 503
                w = s.worker(text_reader=reader_of(reading), servers=servers)
                w.text_reader.server = servers.states[TEXT_READING]
                await s.run(w=w)
                await ask_now(servers.states[TEXT_READING])
                await stays(s.owner, lambda: s.run(w=w), uuid.UUID(got["job_id"]))
                assert codes(caplog) == ["TEMP:TEXT_READING_SERVER_ERROR"] + ["TEMP:TEXT_READING_DOWN"] * 5 and len(reading.pictures) == 1
                reading.status = behind.status = 200
                reading.says("제1조(목적) 여비를 정한다.", top=600)
                await ask_now(servers.states[TEXT_READING])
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
        servers = Switches()
        w = s.worker(text_reader=closed, servers=servers)
        servers.off = {TEXT_READING}
        scan = await s.accepted("규정.pdf", MIXED, "company_admin", mode="new_version", doc_id=doc_id)
        await s.run(w=w)
        await servers.known(TEXT_READING)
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


def test_a_document_that_kills_the_engine_ends_and_the_others_go_on(on_site, monkeypatch):  # noqa: F811
    """읽으면 뒤의 엔진이 죽는 그림. 엔진은 저절로 다시 뜸. 앞단은 늘 떠 있고 엔진이 없으면 500."""
    monkeypatch.setattr(server_state, "EVERY_S", 0.1)
    monkeypatch.setattr(server_state, "LIMIT_S", 0.5)

    async def go(s):
        loop, killers, crashes, restarts = asyncio.get_running_loop(), [], [], []
        async with engines() as (behind,):
            async def restart():
                await asyncio.sleep(0.3)
                await behind.on()

            def fails(picture):
                killers.append(picture)
                if not behind._server.is_serving():
                    return True
                if picture != killers[0]:
                    return False
                crashes.append(1)
                asyncio.run_coroutine_threadsafe(behind.off(), loop).result()
                restarts.append(asyncio.run_coroutine_threadsafe(restart(), loop))
                return True
            with reading_server() as reading:
                reading.fails_on = fails
                reading.says("제1조(목적) 여비를 정한다.", top=600)
                killer = await s.accepted("가.pdf", MIXED, "company_admin", title="가")
                others = [await s.accepted("나.pdf", SCANNED, "company_admin", title="나"), await s.accepted("다.md", MD.format(1).encode(), "company_admin", title="다")]
                servers, reader, dsn = JobServers(), reader_of(reading), await worker_dsn(s)
                servers.states.add(TEXT_READING, *Engines().probes([f"{reading.url}/health", behind.url("/health")]))
                reader.server = servers.states[TEXT_READING]
                async with watched(servers.states):
                    loops = [asyncio.create_task(s.worker(poll_s=0.05, text_reader=reader, servers=servers, retry_delays_s=(0.3,) * 4).loop(dsn, asyncio.Event())) for _ in range(2)]
                    try:
                        async with asyncio.timeout(20):
                            while await s.owner.fetchval("SELECT count(*) FROM pipeline_job"):
                                await asyncio.sleep(0.05)
                    finally:
                        for task in loops:
                            task.cancel()
                        await asyncio.gather(*loops, return_exceptions=True)
                await reader.close()
            ended = await s.result(killer["job_id"])
            assert (ended["outcome"], ended["attempt_count"]) == ("failed", 4) and ended["result_code"].startswith("TEMP:RETRY_EXHAUSTED") and len(crashes) <= 5
            assert [(await s.result(job["job_id"]))["outcome"] for job in others] == ["done", "done"]
            await until(behind._server.is_serving)
    on_site(go)


def test_a_new_upload_goes_before_the_scans_that_wait(on_site):  # noqa: F811
    async def go(s):
        servers = Switches()
        await servers.known(TEXT_READING)
        with reading_server() as reading:
            closed = reader_of(reading)
        closed.server = servers.states[TEXT_READING]
        w = s.worker(text_reader=closed, servers=servers)
        for n in range(4):
            await s.accepted("가.pdf", MIXED, "company_admin", title=f"스캔 {n}")
        await s.run(4, w)
        await s.owner.execute(DUE)
        word = await s.accepted("다.docx", FILES["docx"], "company_admin", title="워드")
        assert (await s.status(word["job_id"], "company_admin"))["queue_position"] == 0  # 앞에 있는 수
        await s.run(w=w)
        assert (await s.result(word["job_id"]))["outcome"] == "done"
        await closed.close()
    on_site(go)


def test_a_scan_does_not_hold_the_worker_when_the_reading_server_is_known_to_be_silent(on_site):  # noqa: F811
    async def go(s):
        async with engines() as (engine,):
            servers = JobServers()
            servers.states.add(TEXT_READING, *Engines().probes([engine.url("/health")]))
            with reading_server() as reading:
                closed = reader_of(reading)
            closed.server, engine.silent = servers.states[TEXT_READING], True
            assert not await ask_now(servers.states[TEXT_READING])
            await s.accepted("가.pdf", MIXED, "company_admin", title="가")
            asked, started = len(engine.asked), time.monotonic()
            await s.run(w=s.worker(text_reader=closed, servers=servers))
            assert time.monotonic() - started < 1.5 and len(engine.asked) == asked
            await closed.close()
    on_site(go)
