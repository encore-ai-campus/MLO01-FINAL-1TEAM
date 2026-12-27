"""정해진 시각 작업의 틀: 계정 확인 · 겹침 잠금 · 시간 상한 · 결과 한 줄 · 종료 코드(실제 PG)."""
import asyncio
import json

import pytest
from job_logs import job_logs
from test_api_rate_limits import isolated_db

from rag_pipeline.jobs import __main__ as jobs
from rag_pipeline.jobs.registry import JOBS, Job
from rag_pipeline.reservation_locks import RECONCILE_LOCK, advisory_lock

__all__ = ["job_logs"]


async def _one_failed(conn, tally):
    tally.done, tally.failed = 2, 1


async def _done(conn, tally):
    tally.done = 3


async def _slow(conn, tally):
    tally.done = 1
    await conn.execute("SELECT pg_sleep(30)")


async def _boom(conn, tally):
    await conn.execute("SELECT 'secret-value'::int")


async def _bad_value(conn, tally):
    raise ValueError("secret-value")


@pytest.mark.parametrize("run,limit,role,code,counts,logged", [
    (_done, 30, "rag_batch", jobs.OK, (3, 0), []),
    (_one_failed, 30, "rag_batch", jobs.FAILED, (2, 1), []),
    (_slow, 0.5, "rag_batch", jobs.FAILED, (1, 0), [("job.failed", "TimeoutError")]),
    (_boom, 30, "rag_batch", jobs.FAILED, (0, 0), [("job.failed", "22P02")]),
    (_bad_value, 30, "rag_batch", jobs.FAILED, (0, 0), [("job.failed", "ValueError")]),  # 작업 도중의 오류는 접속 설정 탓이 아님
    (_done, 30, "rag_pipeline", jobs.MISCONFIGURED, (0, 0), [("job.misconfigured", "JobConfigError")]),
])
@pytest.mark.usefixtures("job_logs")
def test_exit_code_and_single_result_line(run, limit, role, code, counts, logged, monkeypatch, capsys):
    monkeypatch.setitem(JOBS, "fixture", Job(run, "rag_batch", limit, writes_chunks=False))

    async def go():
        async with isolated_db(()) as db:
            monkeypatch.setenv("DATABASE_URL", db.dsn(role))
            got = await asyncio.to_thread(jobs.main, ["fixture"])
            left = await db.owner.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                                           " AND application_name = 'rag_jobs:fixture'")
            return got, left

    got, left = asyncio.run(go())
    out = capsys.readouterr().out
    *events, line = map(json.loads, out.strip().splitlines())
    assert [(e["event"], e["code"]) for e in events] == logged  # 로그가 정말 `out` 에 있어야 아래의 비밀 확인이 뜻이 있음
    assert got == code and left == 0  # 상한에 걸린 문장도 DB 에 남지 않음
    assert list(line) == ["job", "started_at", "took_ms", "done", "failed"]
    assert (line["done"], line["failed"]) == counts and line["started_at"].endswith("+09:00")
    assert "secret-value" not in out


def test_a_database_or_account_that_does_not_exist_is_a_configuration_error(monkeypatch):
    monkeypatch.setitem(JOBS, "fixture", Job(_done, "rag_batch", writes_chunks=False))

    async def go():
        async with isolated_db(()) as db:
            for dsn in (db.dsn("rag_batch") + "_none", db.dsn("no_such_account")):
                monkeypatch.setenv("DATABASE_URL", dsn)
                assert await asyncio.to_thread(jobs.main, ["fixture"]) == jobs.MISCONFIGURED
    asyncio.run(go())


@pytest.mark.parametrize("account,limit", [("rag_pipeline", "1min"), ("rag_batch", "0")])
def test_only_jobs_that_lock_documents_give_up_waiting_for_a_lock(account, limit, monkeypatch):
    seen = []

    async def show(conn, tally):
        seen.append(await conn.fetchval("SHOW lock_timeout"))

    async def go():
        async with isolated_db(()) as db:
            monkeypatch.setitem(JOBS, "fixture", Job(show, account, writes_chunks=False))
            monkeypatch.setenv("DATABASE_URL", db.dsn(account))
            assert await asyncio.to_thread(jobs.main, ["fixture"]) == jobs.OK
    asyncio.run(go())
    assert seen == [limit]


def test_running_twice_at_once_is_busy_not_failed(monkeypatch):
    monkeypatch.setitem(JOBS, "fixture", Job(_done, "rag_batch", writes_chunks=False))

    async def go():
        async with isolated_db(()) as db:
            monkeypatch.setenv("DATABASE_URL", db.dsn("rag_batch"))
            async with advisory_lock(db.owner, RECONCILE_LOCK, "scheduled-job:fixture"):
                busy = await asyncio.to_thread(jobs.main, ["fixture"])
            return busy, await asyncio.to_thread(jobs.main, ["fixture"])

    assert asyncio.run(go()) == (jobs.BUSY, jobs.OK)
