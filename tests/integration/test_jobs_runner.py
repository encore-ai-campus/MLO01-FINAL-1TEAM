"""정해진 시각 작업의 틀: 계정 확인 · 겹침 잠금 · 시간 상한 · 결과 한 줄 · 종료 코드(실제 PG)."""
import asyncio
import json

import pytest
from test_api_rate_limits import isolated_db

from rag_pipeline.jobs import __main__ as jobs
from rag_pipeline.jobs.registry import JOBS, Job
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock


async def _one_failed(conn, tally):
    tally.done, tally.failed = 2, 1


async def _done(conn, tally):
    tally.done = 3


async def _slow(conn, tally):
    tally.done = 1
    await conn.execute("SELECT pg_sleep(30)")


async def _boom(conn, tally):
    await conn.execute("SELECT 'secret-value'::int")


@pytest.mark.parametrize("run,limit,role,code,counts", [
    (_done, 30, "rag_batch", jobs.OK, (3, 0)),
    (_one_failed, 30, "rag_batch", jobs.FAILED, (2, 1)),
    (_slow, 0.5, "rag_batch", jobs.FAILED, (1, 0)),
    (_boom, 30, "rag_batch", jobs.FAILED, (0, 0)),
    (_done, 30, "rag_pipeline", jobs.MISCONFIGURED, (0, 0)),
])
def test_exit_code_and_single_result_line(run, limit, role, code, counts, monkeypatch, capsys):
    monkeypatch.setitem(JOBS, "fixture", Job(run, "rag_batch", limit))

    async def go():
        async with isolated_db(()) as db:
            monkeypatch.setenv("DATABASE_URL", db.dsn(role))
            got = await asyncio.to_thread(jobs.main, ["fixture"])
            left = await db.owner.fetchval("SELECT count(*) FROM pg_stat_activity WHERE application_name = 'rag_jobs:fixture'")
            return got, left

    got, left = asyncio.run(go())
    out = capsys.readouterr().out
    line = json.loads(out.strip().splitlines()[-1])
    assert got == code and left == 0  # 상한에 걸린 문장도 DB 에 남지 않음
    assert list(line) == ["job", "started_at", "took_ms", "done", "failed"]
    assert (line["done"], line["failed"]) == counts and line["started_at"].endswith("+09:00")
    assert "secret-value" not in out


def test_running_twice_at_once_is_busy_not_failed(monkeypatch):
    monkeypatch.setitem(JOBS, "fixture", Job(_done, "rag_batch"))

    async def go():
        async with isolated_db(()) as db:
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_batch"))
            async with advisory_lock(db.owner, RECONCILE_LOCK, "scheduled-job:fixture"):
                busy = await asyncio.to_thread(jobs.main, ["fixture"])
            return busy, await asyncio.to_thread(jobs.main, ["fixture"])

    assert asyncio.run(go()) == (jobs.BUSY, jobs.OK)
