"""정해진 시각 작업 시험의 공용 도우미."""
import asyncio
import json

from rag_pipeline.jobs import __main__ as jobs
from rag_pipeline.jobs.registry import JOBS


def caller(db, monkeypatch, capsys):
    """`await call(이름, *인자)`: 작업 명령을 그 작업의 실제 계정으로 돌려 (종료 코드, done, failed)."""
    async def call(name, *args):
        monkeypatch.setenv("DATABASE_URL", db.dsn(JOBS[name].account))
        capsys.readouterr()
        code = await asyncio.to_thread(jobs.main, [name, *args])
        line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        return code, line["done"], line["failed"]
    return call


async def wait_blocked(owner, name, task) -> None:
    """작업 `name` 의 DB 연결이 잠금을 기다릴 때까지."""
    async with asyncio.timeout(10):
        while not await owner.fetchval(
                "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database() AND application_name = $1"
                " AND wait_event_type = 'Lock')", f"rag_jobs:{name}"):
            assert not task.done(), "잠금을 기다리지 않고 끝남"
            await asyncio.sleep(0.02)
