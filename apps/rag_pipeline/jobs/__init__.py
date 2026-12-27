"""정해진 시각 작업(pipeline.md §8). 실행: `python -m rag_pipeline.jobs <이름>`"""
import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field

import asyncpg

from rag_pipeline.config import Config
from rag_shared.policy_settings import read_policy

log = logging.getLogger(__name__)


class JobConfigError(Exception):
    """다시 해도 같은 설정 잘못(종료 코드 2). 글에 비밀번호 · 문서 ID 를 넣지 않음."""


async def job_setting(conn, key: str):
    """작업이 시작할 때 읽어 끝까지 쓰는 회사 설정. 틀린 값은 다시 해도 같음."""
    try:
        return await read_policy(conn, key)
    except ValueError:
        raise JobConfigError(f"{key} 설정 값이 틀립니다") from None


def job_config() -> Config:
    """저장소를 쓰는 작업의 환경 변수."""
    try:
        return Config.from_env()
    except KeyError as e:
        raise JobConfigError(f"{e.args[0]} 이 없습니다") from None
    except ValueError as e:
        raise JobConfigError(str(e)) from None


async def check_or_config_error(store) -> None:
    """저장소가 스스로 보는 것(폴더의 표시 파일 · 하드 링크)이 틀리면 다시 해도 같음. 닿지 않는 것은 그대로 올려 실패로."""
    try:
        await asyncio.to_thread(store.check)
    except RuntimeError as e:
        raise JobConfigError(str(e)) from None


def job_lock(name: str) -> str:
    """같은 작업이 둘 돌지 않게 하는 잠금의 이름(`RECONCILE_LOCK`)."""
    return f"scheduled-job:{name}"


@dataclass
class Tally:
    """작업이 도는 동안 채움: 시간 상한에 걸려도 그때까지 한 일이 결과 줄에 남음."""
    done: int = 0
    failed: int = 0
    remaining: int | None = None  # 시간이 다 되어 보지 못하고 남은 판과 접수(퇴사자 폐기)
    held_feedback: int | None = None  # 처리가 끝나지 않아 분기 이관이 남겨 둔 신고
    docs: set[str] = field(default_factory=set)  # 다시 매기며 청크를 고친 문서
    more: dict[str, object] = field(default_factory=dict)  # 결과 줄에 더 적을 것(이름 → 수나 까닭). 글 · 용어 · 번호는 넣지 않음

    def retagged(self, row: Mapping, written: int) -> None:
        """판 하나(`retag_one` 에 준 행)에서 고친 청크 수."""
        self.done += written
        if written and (doc_id := row.get("doc_id")):  # 법령의 판에는 없음
            self.docs.add(doc_id)

    def fail(self, error: Exception, what: str) -> None:
        self.failed += 1
        log.warning("%s 처리하지 못함", what, extra={"event": "job.item_failed",
                                              "code": getattr(error, "sqlstate", None) or type(error).__name__})


@contextmanager
def skip_failed(conn, tally: Tally, what: str = "항목 하나를"):
    """문서 하나(`what`)의 DB 오류를 세고 다음 문서로 넘어가게 함. 연결이 끊겼으면 그대로 올림."""
    try:
        yield
    except asyncpg.PostgresError as e:
        if conn.is_closed():
            raise
        tally.fail(e, what)


async def for_each(conn, tally: Tally, doc_ids: Iterable[str], act: Callable[[str], Awaitable[int]]) -> None:
    """문서마다 `act` 를 부르고 고친 수를 셈. 실패한 문서는 세고 넘어감."""
    for doc_id in doc_ids:
        with skip_failed(conn, tally):
            tally.done += await act(doc_id)
