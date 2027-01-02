"""작업 하나가 쓰는 회사 설정과, 작업을 끝내거나 다시 시도할 까닭(`JobError`). 워커와 그 단계들이 같이 씀."""
import logging

from pydantic import BaseModel

from rag_pipeline.index_profile import in_use
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.index_profile import Chunking

log = logging.getLogger(__name__)
SETTING_INVALID = "TEMP:SETTING_INVALID"  # 정책 값이 틀리고 들고 있는 값도 없음: 횟수를 쓰지 않고 대기(`Worker._retry`)


class JobError(Exception):
    """작업을 끝내거나 다시 시도할 까닭. `code` 는 `DATA:*`·`SKIP:*`·`TEMP:*`·`OPS:*`(§4.6)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def job_policy(conn, key: str, last: dict, trace_id: str | None) -> BaseModel:
    """설정 한 행을 읽어 이 작업에만 씀(계획 0.2: 워커는 다음 작업부터). `last` 는 마지막으로 검증을 통과한 값.
    틀린 값이면 앱 둘과 같이 이전 값을 쓰고, 들고 있는 값이 없으면(막 켜진 워커) 고쳐질 때까지 대기."""
    try:
        last[key] = await read_policy(conn, key)
    except ValueError:
        log.warning("작업 설정 검증 실패, %s", "이전 값으로 처리" if key in last else "고쳐질 때까지 작업 대기", extra={
            "event": "worker.setting_invalid", "key": key, "trace_id": trace_id})
        if key not in last:
            raise JobError(SETTING_INVALID) from None
    return last[key]


async def job_sizes(conn) -> Chunking:
    """이 작업이 쪼갤 숫자. 틀린 값이면 고쳐질 때까지 대기: 이전 값으로 쪼개면 첫 조각이 그 값으로 굳음."""
    try:
        return await in_use(conn)
    except ValueError:
        raise JobError(SETTING_INVALID) from None
