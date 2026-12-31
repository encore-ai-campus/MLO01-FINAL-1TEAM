"""운영 로그의 번호: 동시에 온 검색 · 답변과 함께 도는 워커의 작업에서, 번호를 주지 않은 줄에도 그 일의 번호가 붙음."""
import asyncio
import json
import logging

import asyncpg
import pytest
from integration_accounts import LOGIN
from integration_common import FakeEmbedder
from storage_fakes import MemoryOriginalStore
from test_answer_record import app_account, ask  # noqa: F401
from test_api_search import _requester, search  # noqa: F401  (autouse 고정물)
from test_pipeline_worker import _own_rows, doc, make, tok, upload  # noqa: F401

from rag_shared.logs import JsonFormatter


@pytest.fixture
def lines():
    """붙은 때의 번호로 만든 JSON 줄."""
    class Lines(logging.Handler):
        def emit(self, record):
            written.append(json.loads(self.format(record)))
    written, handler, root = [], Lines(), logging.getLogger()
    handler.setFormatter(JsonFormatter("test"))
    root.addHandler(handler)
    yield written
    root.removeHandler(handler)


def test_fallback_lines_of_simultaneous_requests_carry_their_own_numbers(app_account, lines):
    async def run(client, conn):
        answers = await asyncio.gather(*(
            [search(client, LOGIN[who], query="출장비 정산 기준") for who in ("fin", "hr", "admin") * 4] + [ask(client) for _ in range(6)]))
        numbers = [a["trace_id"] if isinstance(a, dict) else a.json()["trace_id"] for a in answers]
        fallbacks = [line["trace_id"] for line in lines if line.get("event") == "search.fallback"]
        assert sorted(fallbacks) == sorted(numbers) and len(set(numbers)) == 18
    app_account(run, embedder=FakeEmbedder(fail=TimeoutError()))


def test_lines_of_workers_running_together_carry_the_number_of_their_job(with_pool, tok, test_dsn, lines, monkeypatch):
    log = logging.getLogger("rag_pipeline.worker")

    async def go(pool):
        store, stop = MemoryOriginalStore(), asyncio.Event()
        jobs = [await upload(pool, store, doc(f"IT-FIN-88{n}"), f"IT-FIN-88{n}") for n in (1, 2, 3, 4)]
        for n, job in enumerate(jobs):
            await pool.execute("UPDATE pipeline_job SET trace_id = $2 WHERE job_id = $1::text::uuid", job.job_id, f"adm-{n}")
            await pool.execute("UPDATE document_intake SET trace_id = $2 WHERE intake_id = $1::text::uuid", job.intake_id, f"adm-{n}")

        async def before_publish(conn, job, plan):
            await asyncio.sleep(0.05)
            log.warning("게시 앞 %s", job.lineage)
            if job.lineage == "IT-FIN-884" and not stuck:
                stuck.append(job)
                await pool.execute("UPDATE pipeline_job SET job_status = 'pending' WHERE job_id = $1", job.job_id)  # 다른 워커가 이어받음
        stuck: list = []
        workers = [make(pool, store, tok, poll_s=0.05, hooks={"before_publish": before_publish}) for _ in range(2)]
        running = [asyncio.create_task(w.loop(test_dsn, stop)) for w in workers]
        async with asyncio.timeout(20):
            while await pool.fetchval("SELECT count(*) FROM pipeline_job"):
                await asyncio.sleep(0.05)
        log.warning("작업 밖")
        stop.set()
        await asyncio.gather(*running)
        assert {(l["msg"], l.get("trace_id")) for l in lines if l["msg"].startswith("게시 앞")} == {
            (f"게시 앞 IT-FIN-88{n + 1}", f"adm-{n}") for n in range(4)}
        assert {l.get("trace_id") for l in lines if l["msg"] == "작업 하나를 끝내지 못함"} == {"adm-3"}
        assert [l.get("trace_id") for l in lines if l["msg"] == "작업 밖"] == [None]
    with_pool(go)
