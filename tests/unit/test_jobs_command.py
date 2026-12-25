"""정해진 시각 작업 명령: DB 없이 알 수 있는 종료 코드."""
import json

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
    ("postgresql://rag_batch:pw-marker@127.0.0.1:1/x", jobs.FAILED),  # 닫힌 포트: DB 가 죽음
])
@pytest.mark.usefixtures("job_logs")
def test_connection_settings_decide_retry(dsn, code, monkeypatch, capsys):
    monkeypatch.setitem(JOBS, "fixture", Job(_never, "rag_batch"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if dsn:
        monkeypatch.setenv("DATABASE_URL", dsn)
    assert jobs.main(["fixture"]) == code
    out = capsys.readouterr().out
    event, _ = map(json.loads, out.strip().splitlines())
    assert event["event"] == ("job.misconfigured" if code == jobs.MISCONFIGURED else "job.failed")
    assert "pw-marker" not in out
