"""시각 표(`schedule.py`)대로 `python -m rag_pipeline.jobs <이름>` 을 부르는 DAG(Airflow 3). DAG 폴더는 이 파일이 있는 폴더.

작업의 내용은 모르고 시각 · 순서 · 다시 하기만 앎. `RAG_JOB_RUNNER_PIPELINE` · `RAG_JOB_RUNNER_BATCH` 는 작업 이름 앞까지의 명령
(예: `/opt/pipe/bin/python -m rag_pipeline.jobs`). 명령은 Airflow 화면에 보이므로 비밀을 적지 않음.
"""
import os
import shlex
import subprocess
from datetime import datetime, timedelta

from airflow.sdk import DAG, CronTriggerTimetable, TriggerRule, Variable, get_current_context, task
from airflow.sdk.exceptions import AirflowFailException, AirflowSkipException
from schedule import JOBS, LAST, TIMEZONE, VARIABLE, plan, read_times

MISCONFIGURED, BUSY = 2, 3  # rag_pipeline.jobs 의 종료 코드
DEFAULTS = {
    "retries": 2,
    "retry_delay": timedelta(minutes=10),
    # 작업은 시간 상한을 스스로 지킴. 이것은 명령이 아예 돌아오지 않을 때 다음 날까지 막지 않게 하는 것(가장 긴 작업의 상한보다 김)
    "execution_timeout": timedelta(hours=12),
}
times, problems = read_times(Variable.get(VARIABLE, default=""))


@task(retries=0)
def check_schedule(found: list[str]) -> None:
    if found:
        raise AirflowFailException("; ".join(found))


@task
def run_job(name: str, runner: str) -> None:
    prefix = shlex.split(os.environ.get(runner, ""))
    if not prefix:
        raise AirflowFailException(f"{runner} 이 비어 있습니다")
    done = subprocess.run([*prefix, name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    print(done.stdout)
    if done.returncode == MISCONFIGURED:
        raise AirflowFailException(f"{name}: 설정이 잘못됨. 다시 해도 같음")
    if done.returncode == BUSY and get_current_context()["ti"].try_number == 1:
        raise AirflowSkipException(f"{name}: 이미 돌고 있음")
    if done.returncode:  # 다시 하기에서 받은 BUSY 도 여기: 앞선 시도가 멈춰 있다는 뜻
        raise RuntimeError(f"{name}: 종료 코드 {done.returncode}")


@task(trigger_rule=TriggerRule.ONE_FAILED, retries=0)
def report_failure() -> None:
    """뒤 작업(maintain)이 성공해도 앞 작업의 실패가 DAG 실행의 실패로 보이게."""
    raise AirflowFailException("실패한 작업이 있습니다")


for item in plan(times):
    with DAG(dag_id=item.dag_id, schedule=CronTriggerTimetable(item.cron, timezone=TIMEZONE), start_date=datetime(2026, 12, 1),
             catchup=False, max_active_runs=1, is_paused_upon_creation=False, default_args=DEFAULTS, tags=["rag"]) as dag:
        calls = {name: run_job.override(task_id=name, trigger_rule=TriggerRule.ALL_DONE)(name, JOBS[name][1]) for name in item.jobs}
        if LAST in calls and len(calls) > 1:
            [call for name, call in calls.items() if name != LAST] >> calls[LAST]
        if item.dag_id == "rag_nightly":
            calls["check_schedule"] = check_schedule(problems)
        list(calls.values()) >> report_failure()
    globals()[item.dag_id] = dag
