"""정해진 시각 작업의 시각 표(Airflow 없이): 작업 등록부와 맞는지, 회사가 적은 시각을 어떻게 읽는지."""
import ast
from pathlib import Path

import pytest
from batch_dags import schedule

from rag_pipeline.jobs.registry import JOBS

RUNNERS = {"rag_pipeline": schedule.PIPELINE, "rag_batch": schedule.BATCH}


def test_every_registered_job_has_a_time_and_the_runner_of_its_account():
    assert {name: runner for name, (_, runner) in schedule.JOBS.items()} == {name: RUNNERS[job.account] for name, job in JOBS.items()}
    assert all(schedule.TIME.fullmatch(at) for at, _ in schedule.JOBS.values())


def test_default_plan_is_expiry_after_midnight_and_one_nightly_bundle_ending_with_maintenance():
    nightly, expiry = schedule.plan({})
    assert (expiry.dag_id, expiry.cron, expiry.jobs) == ("rag_expire_due", "5 0 * * *", ("expire_due",))
    assert (nightly.dag_id, nightly.cron, nightly.jobs[-1]) == ("rag_nightly", "0 3 * * *", "maintain")
    assert set(nightly.jobs) | {"expire_due"} == set(schedule.JOBS)


def test_a_changed_time_moves_only_that_job():
    times, problems = schedule.read_times('{"retag": "01:30", "expire_due": "00:10", "purge_chunks": "03:00"}')
    plans = {p.dag_id: p for p in schedule.plan(times)}
    assert problems == [] and set(plans) == {"rag_nightly", "rag_expire_due", "rag_retag"}
    assert (plans["rag_retag"].cron, plans["rag_expire_due"].cron) == ("30 1 * * *", "10 0 * * *")
    assert "retag" not in plans["rag_nightly"].jobs and "purge_chunks" in plans["rag_nightly"].jobs


@pytest.mark.parametrize("raw,count", [("", 0), ("{}", 0), ("03:00", 1), ("[1]", 1), ('{"retag": "25:00"}', 1), ('{"retag": "3:00"}', 1),
                                       ('{"retag": 3}', 1), ('{"no_job": "03:00", "retag": "0 3 * * *"}', 2)])
def test_wrong_values_are_reported_and_the_default_time_stays(raw, count):
    times, problems = schedule.read_times(raw)
    assert times == {} and len(problems) == count
    assert schedule.plan(times) == schedule.plan({})


def test_schedule_does_not_import_airflow_and_no_folder_hides_the_package():
    tree = ast.parse(Path(schedule.__file__).read_text(encoding="utf-8"))
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert not [n for n in names if n.split(".")[0] == "airflow"]
    assert not (Path(schedule.__file__).parents[1] / "airflow").exists()
