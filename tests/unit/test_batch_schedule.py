"""정해진 시각 작업의 시각 표(Airflow 없이): 작업 등록부와 맞는지, 회사가 적은 시각을 어떻게 읽는지."""
import ast
from pathlib import Path

import pytest
from batch_dags import schedule

from rag_pipeline.jobs.offboarding import LONGEST_S
from rag_pipeline.jobs.registry import JOBS

RUNNERS = {"rag_pipeline": schedule.PIPELINE, "rag_batch": schedule.BATCH}
NIGHT = [job for job, (at, _) in schedule.JOBS.items() if at == schedule.NIGHTLY]


def order(item: schedule.DagPlan) -> dict[str, list[str]]:
    return {job: item.waits_for(job) for job in item.jobs}


def test_every_registered_job_has_a_time_and_the_runner_of_its_account():
    assert {name: runner for name, (_, runner) in schedule.JOBS.items()} == {name: RUNNERS[job.account] for name, job in JOBS.items() if job.scheduled}
    assert all(schedule.TIME.fullmatch(at) for at, _ in schedule.JOBS.values())


def test_default_plan_is_three_timed_dags_and_each_later_job_waits_for_the_earlier_one():
    nightly, *own = schedule.plan({})
    expiry, laws = [p for p in own if p.cron]
    assert (expiry.dag_id, expiry.cron, order(expiry)) == ("rag_expire_due", "5 0 * * *", {"expire_due": [], "quarterly_overdue": ["expire_due"]})
    assert (laws.dag_id, laws.cron, order(laws)) == ("rag_law_sync", "0 2 * * *", {"law_sync": [], "knowledge_upkeep": ["law_sync"]})
    assert (nightly.dag_id, nightly.cron, nightly.jobs) == ("rag_nightly", "0 3 * * *", tuple(NIGHT))
    middle = NIGHT[1:-1]
    assert order(nightly) == {"purge_offboarded": [], **{job: ["purge_offboarded"] for job in middle}, "maintain": ["purge_offboarded", *middle]}
    assert {*expiry.jobs, *laws.jobs, *nightly.jobs} == set(schedule.JOBS)


def test_what_the_bundle_waits_for_has_an_end():
    assert schedule.ONCE == {"purge_offboarded", "llm_candidates"} and JOBS["llm_candidates"].limit_s == 1800
    assert LONGEST_S == 110 * 60 < JOBS["purge_offboarded"].limit_s


def test_a_changed_time_moves_only_that_job():
    times, problems = schedule.read_times('{"retag": "01:30", "expire_due": "00:10", "purge_chunks": "03:00"}')
    plans = {p.dag_id: p for p in schedule.plan(times)}
    assert problems == [] and {i for i, p in plans.items() if p.cron} == {"rag_nightly", "rag_expire_due", "rag_law_sync", "rag_retag"}
    assert (plans["rag_retag"].cron, plans["rag_expire_due"].cron) == ("30 1 * * *", "10 0 * * *")
    assert plans["rag_expire_due"].jobs == ("expire_due", "quarterly_overdue")  # 뒤 작업은 앞 작업을 따라감
    assert "retag" not in plans["rag_nightly"].jobs and "purge_chunks" in plans["rag_nightly"].jobs


def test_the_nightly_bundle_moves_with_maintenance_so_it_still_runs_last():
    moved, expiry, *_ = schedule.plan(dict.fromkeys(NIGHT, "04:00"))
    assert (moved.dag_id, moved.cron, list(moved.jobs)) == ("rag_nightly", "0 4 * * *", NIGHT)
    assert expiry.cron == "5 0 * * *"
    # 옮기지 않은 작업은 제 시각에 따로 돎
    plans = {p.dag_id: p for p in schedule.plan({"maintain": "04:00", "retag": "04:00"})}
    assert (plans["rag_nightly"].cron, plans["rag_nightly"].jobs) == ("0 4 * * *", ("purge_offboarded", "retag", "maintain"))
    assert (plans["rag_purge_chunks"].cron, plans["rag_purge_chunks"].jobs) == ("0 3 * * *", ("purge_chunks",))
    # 종료 작업은 시각이 같아져도 묶음에 들어가지 않음
    expiry = schedule.plan({"expire_due": "03:00"})[1]
    assert (expiry.dag_id, expiry.cron) == ("rag_expire_due", "0 3 * * *")


def test_a_later_job_with_its_own_time_leaves_the_order():
    plans = {p.dag_id: p for p in schedule.plan({"quarterly_overdue": "01:00", "knowledge_upkeep": "02:00", "purge_offboarded": "01:00"})}
    assert (plans["rag_expire_due"].jobs, plans["rag_quarterly_overdue"].cron) == (("expire_due",), "0 1 * * *")
    assert (order(plans["rag_quarterly_overdue"]), order(plans["rag_purge_offboarded"])) == ({"quarterly_overdue": []}, {"purge_offboarded": []})
    assert plans["rag_law_sync"].jobs == ("law_sync", "knowledge_upkeep")  # 앞과 같은 시각이면 그대로 뒤
    assert order(plans["rag_nightly"]) == {**{job: [] for job in NIGHT[1:-1]}, "maintain": NIGHT[1:-1]}


@pytest.mark.parametrize("times", [{}, {"retag": "01:30"}, {"maintain": "04:00"}, {"expire_due": "03:00"}, dict.fromkeys(NIGHT, "04:00"),
                                   dict.fromkeys(schedule.JOBS, "05:00"), {job: f"06:{i:02}" for i, job in enumerate(schedule.JOBS)}])
def test_any_times_keep_the_same_dags_and_give_each_job_exactly_one_timed_place(times):
    plans = schedule.plan(times)
    # 새 DAG 는 꺼진 채 생기므로, 시각을 바꿀 때 DAG 가 새로 생기면 그 작업이 말없이 멈춤
    assert [p.dag_id for p in plans] == ["rag_nightly", *(f"rag_{job}" for job in schedule.JOBS if job != schedule.LAST)]
    assert all(p.jobs[0] == p.dag_id.removeprefix("rag_") for p in plans[1:])
    placed = {job: p.at for p in plans if p.cron for job in p.jobs}
    assert sorted(job for p in plans if p.cron for job in p.jobs) == sorted(schedule.JOBS)
    follows = {**schedule.AFTER, schedule.FIRST: schedule.LAST}
    assert placed == {job: times.get(job, times.get(follows.get(job), at)) for job, (at, _) in schedule.JOBS.items()}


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
