"""정해진 시각 작업의 시각 표(Airflow 없이): 작업 등록부와 맞는지, 회사가 적은 시각을 어떻게 읽는지."""
import ast
from argparse import ArgumentParser
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from batch_dags import schedule

from rag_pipeline.jobs import JobConfigError
from rag_pipeline.jobs.offboarding import NIGHTLY_AT, time_left
from rag_pipeline.jobs.registry import JOBS

RUNNERS = {"rag_pipeline": schedule.PIPELINE, "rag_batch": schedule.BATCH}
NIGHT = [job for job, (at, _) in schedule.JOBS.items() if at == schedule.NIGHTLY]


def test_every_registered_job_has_a_time_and_the_runner_of_its_account():
    assert {name: runner for name, (_, runner) in schedule.JOBS.items()} == {name: RUNNERS[job.account] for name, job in JOBS.items() if job.scheduled}
    assert all(schedule.TIME.fullmatch(at) for at, _ in schedule.JOBS.values())


def test_default_plan_is_expiry_then_overdue_after_midnight_and_one_nightly_bundle_ending_with_maintenance():
    nightly, *own = schedule.plan({})
    expiry, overdue, offboarding, laws, knowledge = [p for p in own if p.cron]
    assert (expiry.dag_id, expiry.cron, expiry.jobs) == ("rag_expire_due", "5 0 * * *", ("expire_due",))
    assert (overdue.dag_id, overdue.cron, overdue.jobs) == ("rag_quarterly_overdue", "30 0 * * *", ("quarterly_overdue",))
    assert (offboarding.dag_id, offboarding.cron, offboarding.jobs) == ("rag_purge_offboarded", "0 1 * * *", ("purge_offboarded",))
    assert (laws.dag_id, laws.cron, laws.jobs) == ("rag_law_sync", "0 2 * * *", ("law_sync",))
    assert (knowledge.dag_id, knowledge.cron, knowledge.jobs) == ("rag_knowledge_upkeep", "30 2 * * *", ("knowledge_upkeep",))
    assert (nightly.dag_id, nightly.cron, nightly.jobs[-1]) == ("rag_nightly", "0 3 * * *", "maintain")
    assert schedule.ONCE == {"llm_candidates"} <= set(nightly.jobs) and JOBS["llm_candidates"].limit_s == 1800  # `maintain` 이 기다리는 길이
    assert set(nightly.jobs) | {"expire_due", "quarterly_overdue", "purge_offboarded", "law_sync", "knowledge_upkeep"} == set(schedule.JOBS)


@pytest.mark.parametrize("at, minutes", [
    ("00:00", 110), ("01:00", 110), ("01:10", 100), ("02:49", 1), ("03:30", 110), ("14:00", 110), ("23:30", 110)])
def test_the_purge_stops_before_the_nightly_bundle(at, minutes):
    assert time_left(datetime.fromisoformat(f"2027-06-01T{at}+09:00").astimezone(UTC), NIGHTLY_AT) == minutes * 60


def test_the_purge_knows_the_time_of_the_bundle_of_the_company():
    assert f"{NIGHTLY_AT:%H:%M}" == schedule.NIGHTLY  # 사람이 부를 때
    assert schedule.options("purge_offboarded", {}) == ["--nightly-at", "03:00"] and schedule.options("retag", {}) == []
    parser = ArgumentParser()
    JOBS["purge_offboarded"].arguments(parser)
    moved = parser.parse_args(schedule.options("purge_offboarded", {"maintain": "00:20", "retag": "05:00"})).nightly_at
    at = datetime.fromisoformat("2027-06-01T23:30+09:00")  # 자정을 넘는 묶음
    assert time_left(at, moved) == 40 * 60
    with pytest.raises(JobConfigError):
        time_left(at + timedelta(minutes=45), moved)


@pytest.mark.parametrize("at", ["02:50", "03:00", "03:10", "03:29"])
def test_a_retry_of_the_purge_does_not_start_beside_the_nightly_bundle(at):
    with pytest.raises(JobConfigError):
        time_left(datetime.fromisoformat(f"2027-06-01T{at}+09:00"), NIGHTLY_AT)


def test_a_changed_time_moves_only_that_job():
    times, problems = schedule.read_times('{"retag": "01:30", "expire_due": "00:10", "purge_chunks": "03:00"}')
    plans = {p.dag_id: p for p in schedule.plan(times)}
    assert problems == [] and {i for i, p in plans.items() if p.cron} == {"rag_nightly", "rag_expire_due", "rag_quarterly_overdue", "rag_purge_offboarded", "rag_law_sync", "rag_knowledge_upkeep", "rag_retag"}
    assert (plans["rag_retag"].cron, plans["rag_expire_due"].cron) == ("30 1 * * *", "10 0 * * *")
    assert "retag" not in plans["rag_nightly"].jobs and "purge_chunks" in plans["rag_nightly"].jobs


def test_the_nightly_bundle_moves_with_maintenance_so_it_still_runs_last():
    moved, expiry, *_ = schedule.plan(dict.fromkeys(NIGHT, "04:00"))
    assert (moved.dag_id, moved.cron, list(moved.jobs)) == ("rag_nightly", "0 4 * * *", NIGHT)
    assert expiry.jobs == ("expire_due",)
    # 옮기지 않은 작업은 제 시각에 따로 돎
    plans = {p.dag_id: p for p in schedule.plan({"maintain": "04:00", "retag": "04:00"})}
    assert (plans["rag_nightly"].cron, plans["rag_nightly"].jobs) == ("0 4 * * *", ("retag", "maintain"))
    assert (plans["rag_purge_chunks"].cron, plans["rag_purge_chunks"].jobs) == ("0 3 * * *", ("purge_chunks",))
    # 종료 작업은 시각이 같아져도 묶음에 들어가지 않음
    expiry = schedule.plan({"expire_due": "03:00"})[1]
    assert (expiry.dag_id, expiry.cron) == ("rag_expire_due", "0 3 * * *")


@pytest.mark.parametrize("times", [{}, {"retag": "01:30"}, {"maintain": "04:00"}, {"expire_due": "03:00"}, dict.fromkeys(NIGHT, "04:00"),
                                   dict.fromkeys(schedule.JOBS, "05:00"), {job: f"06:{i:02}" for i, job in enumerate(schedule.JOBS)}])
def test_any_times_keep_the_same_dags_and_give_each_job_exactly_one_timed_place(times):
    plans = schedule.plan(times)
    # 새 DAG 는 꺼진 채 생기므로, 시각을 바꿀 때 DAG 가 새로 생기면 그 작업이 말없이 멈춤
    assert [p.dag_id for p in plans] == ["rag_nightly", *(f"rag_{job}" for job in schedule.JOBS if job != schedule.LAST)]
    assert all(p.jobs == (p.dag_id.removeprefix("rag_"),) for p in plans[1:])
    placed = {job: p.at for p in plans if p.cron for job in p.jobs}
    assert sorted(job for p in plans if p.cron for job in p.jobs) == sorted(schedule.JOBS)
    assert placed == {job: times.get(job, at) for job, (at, _) in schedule.JOBS.items()}


def test_every_dag_is_registered_paused():
    """Airflow 의 전역 기본값(`dags_are_paused_at_creation`)에 기대지 않음: 켜는 것은 DB 증분과 앱 배포가 끝난 뒤 사람이 함."""
    source = Path(schedule.__file__).with_name("rag_jobs.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    dags = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "DAG"]
    paused = [{k.arg: ast.unparse(k.value) for k in dag.keywords}.get("is_paused_upon_creation") for dag in dags]
    assert paused == ["True"]
    # ensure_partitions 와 archive_quarters 가 나란히 돌아 교착하지 않도록 순서 간선이 있어야 함
    assert 'calls["ensure_partitions"] >> calls["archive_quarters"]' in source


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
