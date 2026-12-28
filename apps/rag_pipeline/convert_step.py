"""문서 처리 워커의 첫 단계: 올린 Word · 한글 · PDF 를 글로 바꿈(pipeline.md §4.4).

한 번에 하나만 바꿉니다. 워커는 업로드와 승인 · 되돌리기를 같은 줄에서 가져가므로, 오래 걸리는 PDF 가 워커를 모두 차지하면 승인이
멈춥니다. 스캔본의 글자를 읽는 동안에도 쥐고 있어, 읽는 시간의 끝은 회사 설정 `scan` 에 있습니다. 차례는 세션 잠금 하나이고 작업을 가져오기 **전에** 잡습니다. 못 잡은 워커는 바꿀 것이 없는 작업만 고르므로 작업 행 ·
횟수 · 대기 순번이 그대로입니다. 워커가 죽거나 연결이 끊기면 PG 가 잠금을 풉니다.
"""
import logging
from dataclasses import dataclass, replace
from functools import partial
from time import monotonic
from typing import Any

from rag_pipeline.convert.errors import Converted, ConvertError, Limits, is_from_picture
from rag_pipeline.convert.pii_left import kinds_left, left_codes
from rag_pipeline.convert.process import Reading, convert
from rag_pipeline.job_setting import JobError, job_policy
from rag_pipeline.original import Original
from rag_pipeline.reservation_locks import connection_lost, try_advisory_lock, unlock_advisory
from rag_pipeline.server_check import ask_reader
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.processing import Processed
from rag_shared.salary import salary_notices, tells_of_pay
from rag_shared.text_reading import ReadFailed
from rag_shared.upload_formats import MARKDOWN

log = logging.getLogger(__name__)
CONVERT_LOCK = 7  # 잠금 종류 번호(pipeline.md §2)
CONVERT_KEY = "convert"


@dataclass
class ConvertTurn:
    """이 연결이 잡은 변환 차례. 변환이 끝나면 임베딩 전에 놓음(두 번 놓아도 됨)."""
    conn: Any
    held: bool = False

    async def take(self) -> bool:
        self.held = await try_advisory_lock(self.conn, CONVERT_LOCK, CONVERT_KEY)
        return self.held

    async def give(self) -> None:
        if self.held and not connection_lost(self.conn):
            await unlock_advisory(self.conn, CONVERT_LOCK, CONVERT_KEY)
        self.held = False


async def convert_original(worker, conn, job, original: Original) -> tuple[str, tuple[str, ...]]:
    """(글, 변환 경고). 올린 Markdown 은 그대로이고 경고가 없음. 상한은 이 작업을 처리할 때의 설정이고, 바꾸는 동안 트랜잭션을 열지 않음."""
    if original.source_format != job.source_format:  # 접수 기록과 다른 모양의 원본
        raise JobError("DATA:INVALID_VALUE:file")
    if original.source_format == MARKDOWN:
        return original.text, ()
    policy = await job_policy(conn, "upload_formats", worker.last_policy, job.trace_id)
    reading = Reading.of(worker.text_reader, await job_policy(conn, "scan", worker.last_policy, job.trace_id))
    if reading and job.attempt_count:
        reading = replace(reading, ask_first=partial(ask_reader, reading.reader))
    done = await _converted(original, Limits(policy.max_pages, policy.timeout_seconds, memory_bytes=worker.convert_memory_bytes), reading, job.trace_id)
    if job.convert_turn is not None:
        await job.convert_turn.give()
    return original.text + done.markdown, done.warnings


async def _converted(original: Original, limits: Limits, reading: Reading | None, trace_id: str | None) -> Converted:
    """변환 실패의 이름은 작업 결과에 그대로 남고 다시 하지 않음. 글자 읽기 서버가 답하지 않은 것은 다시 함."""
    started = monotonic()
    try:
        return await convert(original.file, original.source_format, limits, reading)
    except ConvertError as e:
        log.warning("문서를 글로 바꾸지 못함", extra={"event": "worker.convert_failed", "trace_id": trace_id, "code": e.code,
                                           "format": original.source_format, "duration_ms": round((monotonic() - started) * 1000)})
        raise JobError(e.code) from None
    except ReadFailed as e:
        raise JobError(e.job_code) from None
    except OSError:  # 프로세스 수나 메모리가 모자라 띄우지 못함. DB 오류와 갈라 다시 함
        raise JobError("TEMP:CONVERT_START") from None


def version_warnings(converted: tuple[str, ...], done: Processed, titles: tuple[str, ...]) -> tuple[str, ...]:
    """판에 남길 경고: 변환 경고, 제목과 가린 본문에 남은 번호, 급여로 보고 가렸거나 급여로 보이는데 남은 것.
    바꾼 글을 받아 Markdown 으로 다시 올릴 수 있으므로 형식을 가리지 않음."""
    title, masked = done.meta["title"], done.body
    return (*sorted((*converted, *left_codes(title, masked))), *salary_notices(title, masked, done.pii_counts.get("salary", 0), titles))


def must_be_read(warnings: tuple[str, ...], policy: InputPiiPolicy) -> bool:
    """올린 사람이 누구든 사람이 본 뒤에 게시할 판인지: 급여로 보이는 것이 있거나 그림에서 읽은 글자가 들었거나(설정이 아님), 가린 뒤에도 막는 종류(설정 `input_pii_policy.block_types`)의
    번호가 남음. `warnings` 는 판의 경고."""
    return any((tells_of_pay(warnings), is_from_picture(warnings), not kinds_left(warnings).isdisjoint(policy.block_types)))
