"""작업 이름 → 함수 · DB 계정 · 시간 상한. 작업을 더할 때 `JOBS` 에 한 줄. 언제 도는지는 `apps/batch_dags/schedule.py`."""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

DEFAULT_LIMIT_S = 2 * 3600.0


class JobConfigError(Exception):
    """다시 해도 같은 설정 잘못(종료 코드 2). 글에 비밀번호 · 문서 ID 를 넣지 않음."""


@dataclass
class Tally:
    """작업이 도는 동안 채움: 시간 상한에 걸려도 그때까지 한 일이 결과 줄에 남음."""
    done: int = 0
    failed: int = 0


@dataclass(frozen=True)
class Job:
    run: Callable[..., Awaitable[None]]  # (conn, tally)
    account: str
    limit_s: float = DEFAULT_LIMIT_S


JOBS: dict[str, Job] = {}
