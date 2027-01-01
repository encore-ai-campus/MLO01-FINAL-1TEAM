"""정해진 시각 작업의 시각 표: 작업마다 기본 시각(한국 시간, 날마다)과 부르는 계정. Airflow 를 import 하지 않아 Airflow 없이 확인할 수 있음.

회사가 시각을 바꾸려면 Airflow 변수 `rag_job_schedule` 에 `{"retag": "02:00"}` 처럼 바꿀 작업만 적음. DAG 파일을 다시 읽을 때 반영됨.
"""
import json
import re
from dataclasses import dataclass

TIMEZONE = "Asia/Seoul"
VARIABLE = "rag_job_schedule"
NIGHTLY = "03:00"
LAST = "maintain"  # 같은 묶음의 다른 작업이 끝난 뒤(성공 · 실패 상관없이)
ONCE = frozenset({"llm_candidates"})  # 실패해도 다시 부르지 않고 다음 밤에 잇는 작업: 다시 부르면 `LAST` 가 그만큼 더 기다림
PIPELINE, BATCH = "RAG_JOB_RUNNER_PIPELINE", "RAG_JOB_RUNNER_BATCH"  # 명령 앞부분을 적는 환경 변수. DB 계정마다 하나
TIME = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")

# 작업 → (기본 시각, 명령 앞부분). 기본이 03:00 인 작업 가운데 `maintain` 과 시각이 같은 것은 묶음(`rag_nightly`)에서, 나머지는 자기 DAG 에서 돎
JOBS = {
    "expire_due": ("00:05", PIPELINE),
    "quarterly_overdue": ("00:30", PIPELINE),  # 종료 작업이 닫은 문서의 점검도 닫게 그 뒤에
    "purge_offboarded": ("01:00", PIPELINE),  # 1시간 50분까지. 묶음의 10분 앞에 멈추고 30분 뒤까지 시작하지 않으므로 그때로 옮기지 않음
    "law_sync": ("02:00", PIPELINE),
    "knowledge_upkeep": ("02:30", PIPELINE),  # 법령을 받은 뒤
    "deactivate_expired": (NIGHTLY, BATCH),
    "purge_login_records": (NIGHTLY, BATCH),
    "retag": (NIGHTLY, PIPELINE),
    "llm_candidates": (NIGHTLY, PIPELINE),
    "purge_chunks": (NIGHTLY, BATCH),
    "purge_law_chunks": (NIGHTLY, BATCH),
    "purge_job_results": (NIGHTLY, BATCH),
    "purge_answer_runs": (NIGHTLY, BATCH),
    "purge_answer_pending": (NIGHTLY, BATCH),
    "purge_lineage_lake": (NIGHTLY, BATCH),
    "compact_lineage_lake": (NIGHTLY, BATCH),
    "detach_lineage_quarters": (NIGHTLY, BATCH),
    "purge_ops_incidents": (NIGHTLY, BATCH),
    "purge_rate_counters": (NIGHTLY, BATCH),
    "ensure_partitions": (NIGHTLY, BATCH),
    "archive_quarters": (NIGHTLY, BATCH),
    "prune_graph": (NIGHTLY, BATCH),
    "purge_swap_backup": (NIGHTLY, PIPELINE),
    LAST: (NIGHTLY, BATCH),
}


@dataclass(frozen=True)
class DagPlan:
    dag_id: str
    at: str | None  # 없으면 저절로 돌지 않음
    jobs: tuple[str, ...]

    @property
    def cron(self) -> str | None:
        if self.at is None:
            return None
        hour, minute = self.at.split(":")
        return f"{int(minute)} {int(hour)} * * *"


def options(job: str, times: dict[str, str]) -> list[str]:
    """명령에 더 적을 것. 퇴사자 폐기는 새벽 묶음과 겹치지 않게 묶음의 시각을 알아야 함."""
    return ["--nightly-at", times.get(LAST, NIGHTLY)] if job == "purge_offboarded" else []


def read_times(raw: str) -> tuple[dict[str, str], list[str]]:
    """변수 글 → (올바른 시각만, 틀린 것의 설명). 틀린 작업은 기본 시각으로 돌고 설명은 밤 묶음의 첫 작업이 실패로 알림."""
    if not raw.strip():
        return {}, []
    try:
        given = json.loads(raw)
    except ValueError:
        given = None
    if not isinstance(given, dict):
        return {}, [f"{VARIABLE}: 작업 이름과 시각의 JSON 객체여야 합니다"]
    times, problems = {}, []
    for job, at in given.items():
        if job not in JOBS:
            problems.append(f"{job}: 모르는 작업입니다")
        elif not isinstance(at, str) or not TIME.fullmatch(at):
            problems.append(f"{job}: 시각은 HH:MM 이어야 합니다 ({at!r})")
        else:
            times[job] = at
    return times, problems


def plan(times: dict[str, str]) -> list[DagPlan]:
    """묶음의 시각은 `maintain` 의 시각: 밤 작업을 모두 옮겨도 `maintain` 이 나머지가 끝난 뒤에 돎.

    DAG 이름의 목록은 시각과 상관없이 같음: 묶음에 든 작업의 DAG 도 시각 없이 있음. 새 DAG 는 꺼진 채 생기므로, 시각을 바꿀 때 생기면 그 작업이 말없이 멈춤.
    """
    at = {job: times.get(job, default) for job, (default, _) in JOBS.items()}
    nightly = tuple(job for job, (default, _) in JOBS.items() if default == NIGHTLY and at[job] == at[LAST])
    return [DagPlan("rag_nightly", at[LAST], nightly),
            *(DagPlan(f"rag_{job}", None if job in nightly else at[job], (job,)) for job in JOBS if job != LAST)]
