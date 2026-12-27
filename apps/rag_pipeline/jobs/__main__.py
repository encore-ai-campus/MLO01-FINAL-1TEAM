"""정해진 시각 작업 하나를 돌리는 명령: `python -m rag_pipeline.jobs <이름>`(환경 변수 `DATABASE_URL`). 작업이 받는 인자는 등록부의 `Job.arguments`.

Airflow 도 사람도 같은 명령을 부름. 마지막 줄에 결과 한 줄(JSON)을 내고 종료 코드로 알림:
0 끝남 / 1 실패(다시 하면 될 수 있음) / 2 설정 잘못(다시 해도 같음) / 3 같은 작업이 이미 돌고 있거나 임베딩 모델을 바꾸는 중.
조각의 표를 쓰는 작업(`Job.writes_chunks`)만 바꾸는 동안 멈추고, 하루를 넘기면 3 이 아니라 1 로 알림.
"""
import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime

import asyncpg

from rag_pipeline.jobs import JobConfigError, Tally, job_lock
from rag_pipeline.jobs.registry import JOBS, PIPELINE
from rag_pipeline.reservation_locks import LOCK_SESSION, RECONCILE_LOCK, try_advisory_lock
from rag_pipeline.swap_gate import read_record, writing
from rag_shared import logs
from rag_shared.current_version import KST

log = logging.getLogger(__name__)
OK, FAILED, MISCONFIGURED, BUSY = 0, 1, 2, 3
CONNECT_TIMEOUT_S = CLOSE_TIMEOUT_S = 10
# 문서를 고치는 작업은 사전 잠금을 쥔 채 문서 행을 기다려, 오래 기다리면 사전 편집과 업로드 게시까지 멈춤.
# `rag_batch` 에는 걸지 않음: 색인 다시 만들기가 잠금을 기다리다 끊기면 못 쓰는 색인이 남음
LOCK_TIMEOUT = "1min"
# 다시 접속해도 같은 것: 읽을 수 없는 주소(ValueError), 없는 DB(3D000), 없는 계정 · 틀린 비밀번호(28…)
WRONG_ADDRESS = (ValueError, asyncpg.InvalidCatalogNameError, asyncpg.InvalidAuthorizationSpecificationError)


async def _close(conn) -> None:
    try:
        await conn.close(timeout=CLOSE_TIMEOUT_S)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        conn.terminate()


async def _run_alone(conn, name: str, options: dict, tally: Tally) -> int:
    job = JOBS[name]
    if not await conn.fetchval("SELECT session_user = $1 AND current_user = $1", job.account):
        raise JobConfigError(f"이 작업의 DB 계정은 {job.account} 입니다")
    if not await try_advisory_lock(conn, RECONCILE_LOCK, job_lock(name)):  # 연결을 닫을 때 풀림
        return BUSY
    if not job.writes_chunks:
        await job.run(conn, tally, **options)
        return FAILED if tally.failed else OK
    async with writing(conn) as may_write:
        if not may_write:
            return await _stopped_by_swap(conn)
        await job.run(conn, tally, **options)
    return FAILED if tally.failed else OK


async def _stopped_by_swap(conn) -> int:
    if (record := await read_record(conn)) and record.is_overdue:
        log.error("임베딩 모델 교체가 하루 넘게 끝나지 않아 돌지 못함", extra={"event": "job.swap_overdue"})
        return FAILED
    log.warning("임베딩 모델을 바꾸는 중이라 돌지 않음", extra={"event": "job.swap_in_progress"})
    return BUSY


async def _connect(name: str):
    job, dsn = JOBS[name], os.environ.get("DATABASE_URL")
    if not dsn:
        raise JobConfigError("DATABASE_URL 이 없습니다")
    # statement_timeout: 이 프로세스가 죽어도 DB 에 남은 문장이 상한에서 끝남. command_timeout: 응답 없는 DB 의 ROLLBACK 도 끝남
    settings = LOCK_SESSION | {"statement_timeout": str(int(job.limit_s * 1000)), "application_name": f"rag_jobs:{name}"}
    if job.account == PIPELINE:
        settings["lock_timeout"] = LOCK_TIMEOUT
    try:
        return await asyncpg.connect(dsn, timeout=CONNECT_TIMEOUT_S, command_timeout=job.limit_s, server_settings=settings)
    except WRONG_ADDRESS as e:  # 오류 글에는 비밀번호가 들 수 있어 종류만 옮김
        raise JobConfigError(f"DATABASE_URL 로 접속할 수 없습니다({getattr(e, 'sqlstate', None) or type(e).__name__})") from None


async def _execute(name: str, options: dict, tally: Tally) -> int:
    conn = await _connect(name)
    try:
        async with asyncio.timeout(JOBS[name].limit_s):
            return await _run_alone(conn, name, options, tally)
    finally:
        await _close(conn)


async def _run(name: str, options: dict, tally: Tally) -> int:
    try:
        return await _execute(name, options, tally)
    except JobConfigError as e:
        log.error("작업 설정이 잘못됨: %s", e, extra={"event": "job.misconfigured", "code": type(e).__name__})
        return MISCONFIGURED
    except Exception as e:
        log.error("작업 실패", exc_info=True, extra={"event": "job.failed", "code": getattr(e, "sqlstate", None) or type(e).__name__})
        return FAILED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rag_pipeline.jobs", description="정해진 시각 작업 하나를 돌립니다")
    names = parser.add_subparsers(dest="job", required=True, metavar="<이름>")  # 모르는 이름 · 인자는 argparse 가 코드 2 로 끝냄
    for known, job in sorted(JOBS.items()):
        job.arguments(names.add_parser(known))
    options = vars(parser.parse_args(argv))
    name = options.pop("job")
    logs.setup("rag_jobs")
    started, clock, tally = datetime.now(KST), time.monotonic(), Tally()
    code = asyncio.run(_run(name, options, tally))
    extra = {name: value for name in ("held_feedback", "remaining") if (value := getattr(tally, name)) is not None}
    print(json.dumps({"job": name, "started_at": started.isoformat(timespec="seconds"),
                      "took_ms": int((time.monotonic() - clock) * 1000), "done": tally.done, "failed": tally.failed, **extra, **tally.more}), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
