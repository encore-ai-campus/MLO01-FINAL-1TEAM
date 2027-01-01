"""시각 표(`schedule.py`)대로 `python -m rag_pipeline.jobs <이름>` 을 부르는 DAG(Airflow 3). DAG 폴더는 이 파일이 있는 폴더.

작업의 내용은 모르고 시각 · 순서 · 다시 하기만 앎. `RAG_JOB_RUNNER_PIPELINE` · `RAG_JOB_RUNNER_BATCH` 는 작업 이름 앞까지의 명령
(예: `/opt/pipe/bin/python -m rag_pipeline.jobs`). 명령은 Airflow 화면에 보이므로 비밀을 적지 않음.

운영: DAG 는 모두 꺼진 채 등록됨. DB 증분과 앱 배포가 끝난 뒤 켬.
- 처음 한 번, 모두 켜기: `airflow dags unpause --treat-dag-id-as-regex '^rag_' --yes` (손으로 꺼 둔 것도 켜짐)
- 켤 때 시각이 지난 지 10분 안이면 그 한 번은 바로 돎
- 시각이 없는 DAG(묶음이나 앞 작업의 DAG 에서 도는 작업)도 켜 둠. 그래야 시각을 바꿨을 때 다시 켜지 않아도 돎
- 판을 올려 작업이 더해지면 그 DAG 만 켬: `airflow dags unpause rag_<작업>`
- 손으로 끈 것(`airflow dags pause rag_<작업>`)은 파일을 다시 읽거나 스케줄러를 다시 띄워도 꺼진 채임. 묶음에서 도는 작업은 자기 DAG 를 꺼도 묶음에서 돎
- 앞 작업 뒤에 도는 것(`rag_expire_due` 의 `quarterly_overdue`, `rag_law_sync` 의 `knowledge_upkeep`)도 같음. 앞 작업의 DAG 를 끄면 뒤 작업도 멈춤
- `rag_job_schedule` 에 뒤 작업의 시각을 따로 적으면 자기 DAG 에서 그 시각에 돌고, 앞 작업이 끝나기를 기다리지 않음
- 묶음을 옮기려면 새벽 작업 모두에 같은 시각을 적음(`purge_offboarded` 는 적지 않아도 `maintain` 을 따라감). 적지 않은 작업은 03:00 에 저마다 돌아 순서에서 빠짐
"""
import os
import shlex
import subprocess
from datetime import timedelta

from airflow.sdk import DAG, CronTriggerTimetable, TriggerRule, Variable, get_current_context, task
from airflow.sdk.exceptions import AirflowFailException, AirflowSkipException
from schedule import JOBS, ONCE, TIMEZONE, VARIABLE, plan, read_times

MISCONFIGURED, BUSY = 2, 3  # rag_pipeline.jobs 의 종료 코드
DEFAULTS = {
    "retries": 2,
    "retry_delay": timedelta(minutes=10),
    # 작업은 시간 상한을 스스로 지킴. 이것은 명령이 아예 돌아오지 않을 때 다음 날까지 막지 않게 하는 것(가장 긴 작업의 상한보다 김)
    "execution_timeout": timedelta(hours=12),
}
# `start_date` 를 적지 않음: 적으면 새 DAG 가 지나간 시각의 것을 그 자리에서 돎. 시각이 막 지난 때에 파일을 다시 읽어도 첫 실행을 건너뛰지 않게
# 10분을 둠(주지 않으면 Airflow 는 하루의 10%인 2.4시간으로 봄). 한 번이라도 돈 DAG 에는 듣지 않음
JUST_MISSED = timedelta(minutes=10)
times, problems = read_times(Variable.get(VARIABLE, default=""))


@task(retries=0)
def check_schedule(found: list[str]) -> None:
    if found:
        raise AirflowFailException("; ".join(found))


def _may_skip(name: str) -> bool:
    return name not in ONCE and get_current_context()["ti"].try_number == 1


@task
def run_job(name: str, runner: str) -> None:
    prefix = shlex.split(os.environ.get(runner, ""))
    if not prefix:
        raise AirflowFailException(f"{runner} 이 비어 있습니다")
    done = subprocess.run([*prefix, name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    print(done.stdout)
    if done.returncode == MISCONFIGURED:
        raise AirflowFailException(f"{name}: 설정이 잘못됨. 다시 해도 같음")
    if done.returncode == BUSY and _may_skip(name):
        raise AirflowSkipException(f"{name}: 이미 돌고 있음")
    if done.returncode:  # 다시 하기 · ONCE 작업에서 받은 BUSY 도 여기: 겹침이나 멈춤을 건너뛰지 않음
        raise RuntimeError(f"{name}: 종료 코드 {done.returncode}")


@task(trigger_rule=TriggerRule.ONE_FAILED, retries=0)
def report_failure() -> None:
    """뒤 작업이 성공해도 앞 작업의 실패가 DAG 실행의 실패로 보이게."""
    raise AirflowFailException("실패한 작업이 있습니다")


for item in plan(times):
    timetable = CronTriggerTimetable(item.cron, timezone=TIMEZONE, run_immediately=JUST_MISSED) if item.cron else None
    with DAG(dag_id=item.dag_id, schedule=timetable, catchup=False, max_active_runs=1, is_paused_upon_creation=True,
             default_args=DEFAULTS, tags=["rag"]) as dag:
        calls = {name: run_job.override(task_id=name, trigger_rule=TriggerRule.ALL_DONE, retries=0 if name in ONCE else DEFAULTS["retries"])(name, JOBS[name][1]) for name in item.jobs}
        for name in item.jobs:
            for earlier in item.waits_for(name):
                calls[earlier] >> calls[name]
        if "ensure_partitions" in calls and "archive_quarters" in calls:
            calls["ensure_partitions"] >> calls["archive_quarters"]
        if "ensure_partitions" in calls and "detach_lineage_quarters" in calls:
            calls["ensure_partitions"] >> calls["detach_lineage_quarters"]
        if item.dag_id == "rag_nightly":
            calls["check_schedule"] = check_schedule(problems)
        list(calls.values()) >> report_failure()
    globals()[item.dag_id] = dag
