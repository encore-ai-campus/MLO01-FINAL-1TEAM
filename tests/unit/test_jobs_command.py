"""정해진 시각 작업 명령: DB 없이 알 수 있는 종료 코드."""
import json

import asyncpg
import pytest
from job_logs import job_logs

from rag_pipeline.jobs import __main__ as jobs
from rag_pipeline.jobs.registry import JOBS, Job

__all__ = ["job_logs"]


async def _never(conn, tally):
    raise AssertionError("연결 전에 끝나야 함")


def test_unknown_job_is_a_configuration_error():
    with pytest.raises(SystemExit) as e:
        jobs.main(["no-such-job"])
    assert e.value.code == jobs.MISCONFIGURED


@pytest.mark.parametrize("dsn,code", [
    (None, jobs.MISCONFIGURED),
    ("http://user:pw-marker@127.0.0.1/x", jobs.MISCONFIGURED),
    ("pw-marker", jobs.MISCONFIGURED),
    ("postgresql://rag_batch:pw-marker@127.0.0.1:notaport/x", jobs.MISCONFIGURED),
    ("postgresql://rag_batch:pw-marker/x@127.0.0.1:1/x", jobs.MISCONFIGURED),  # 비밀번호의 / 와 # 은 %2F · %23 으로 적어야 함
    ("postgresql://rag_batch:pw-marker#x@127.0.0.1:1/x", jobs.MISCONFIGURED),
    ("postgresql://rag_batch:pw-marker@127.0.0.1:1/x", jobs.FAILED),  # 닫힌 포트: DB 가 죽음
])
@pytest.mark.usefixtures("job_logs")
def test_connection_settings_decide_retry(dsn, code, monkeypatch, capsys):
    monkeypatch.setitem(JOBS, "fixture", Job(_never, "rag_batch", writes_chunks=False))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if dsn:
        monkeypatch.setenv("DATABASE_URL", dsn)
    assert jobs.main(["fixture"]) == code
    out = capsys.readouterr().out
    event, _ = map(json.loads, out.strip().splitlines())
    assert event["event"] == ("job.misconfigured" if code == jobs.MISCONFIGURED else "job.failed")
    assert "pw-marker" not in out


@pytest.mark.parametrize("error,code", [
    (asyncpg.InvalidPasswordError, jobs.MISCONFIGURED),
    (asyncpg.InvalidAuthorizationSpecificationError, jobs.MISCONFIGURED),
    (asyncpg.InvalidCatalogNameError, jobs.MISCONFIGURED),
    (asyncpg.TooManyConnectionsError, jobs.FAILED),
    (asyncpg.CannotConnectNowError, jobs.FAILED),
    (TimeoutError, jobs.FAILED),
])
@pytest.mark.usefixtures("job_logs")
def test_only_refusals_that_stay_the_same_are_configuration_errors(error, code, monkeypatch, capsys):
    async def refuse(*args, **kwargs):
        raise error("pw-marker")
    monkeypatch.setitem(JOBS, "fixture", Job(_never, "rag_batch", writes_chunks=False))
    monkeypatch.setenv("DATABASE_URL", "postgresql://rag_batch@127.0.0.1/x")
    monkeypatch.setattr(asyncpg, "connect", refuse)
    assert jobs.main(["fixture"]) == code
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 2 and "pw-marker" not in out
