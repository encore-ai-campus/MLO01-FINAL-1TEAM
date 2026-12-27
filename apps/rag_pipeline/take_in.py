"""파일 하나를 받아들임: 작업 예약 → 원본 저장 → 접수 확정(pipeline.md §3.1 9 ~ 11). 업로드 API 와 이관 명령이 같은 것을 부름.
누가 무엇을 올릴 수 있는지와 입력 검사는 부르는 쪽이 마친 뒤임."""
import contextlib
import hashlib
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import asyncpg

from rag_pipeline.intake_store import TRANSIENT, Job, PgIntake, Reservation
from rag_pipeline.storage import StorageError, UploadReservation, VersionRef, original_key
from rag_shared.errors import ApiError
from rag_shared.upload_formats import FORMATS

Put = Callable[[str, bytes, UploadReservation], Awaitable[VersionRef]]


@dataclass(frozen=True)
class Arrival:
    """받아들일 것과 그 접수."""
    doc_id: str
    assign: str | None  # 새 문서에 매길 번호의 앞부분. 있으면 `doc_id` 는 검사할 때 쓴 임시 번호
    is_new: bool
    uploader: str
    trace_id: str
    reservation: Reservation
    detail: Mapping[str, Any]  # 감사에 더하는 칸
    ip: str | None = None


async def _stored(putting: Awaitable[VersionRef], abandon: Callable[[], Awaitable[None]]) -> VersionRef:
    """저장되지 않은 것이 확실할 때만 예약을 버림. 모르면 남겨 두어 대조가 저장소를 보고 정함."""
    try:
        return await putting
    except Exception as exc:
        if isinstance(exc, StorageError) and exc.definitive_put_failure:
            await abandon()
        if isinstance(exc, RuntimeError):
            raise
        raise ApiError(503, "SERVICE_UNAVAILABLE", "원본을 저장하지 못했습니다. 잠시 뒤 다시 올려 주세요.") from None


async def take_in(intake: PgIntake, put: Put, arrival: Arrival, content: Callable[[str], bytes]) -> Job:
    """`content` 는 정한 문서 번호로 저장할 바이트를 만듦."""
    job, job_id, reservation, trace_id = None, str(uuid.uuid4()), arrival.reservation, arrival.trace_id
    try:
        async with intake.upload_session(job_id) as session:
            doc_id = await session.reserve(job_id, arrival.doc_id, uploader=arrival.uploader, new_doc=arrival.is_new, trace_id=trace_id,
                                           assign=arrival.assign, reservation=reservation)
            data = content(doc_id)
            sha = hashlib.sha256(data).hexdigest()
            await session.prepare_put(job_id, sha, len(data))
            ref = await _stored(put(doc_id, data, UploadReservation(
                reservation.intake_id, arrival.uploader, len(data), sha, media_type=FORMATS[reservation.source_format].media_type)),
                lambda: session.abandon(job_id, doc_id, "OPS:RAW_PUT_FAILED", trace_id))
            job = Job(job_id, arrival.uploader, doc_id, ref.uri, ref.version_id, sha, reservation.intake_id, warnings=reservation.warnings,
                      trace_id=trace_id, requires_review=reservation.requires_review, source_format=reservation.source_format)
            detail = {"intake_id": reservation.intake_id, "doc_id": doc_id, "object_key": original_key(doc_id), "object_version": ref.version_id,
                      "sha256": sha, "warnings": len(reservation.warnings), "requires_review": reservation.requires_review,
                      "source_format": reservation.source_format, "trace_id": trace_id, **reservation.stated, **arrival.detail}
            await session.record_intake(job, source_type=reservation.source_type, detail=detail, ip=arrival.ip)
    except (ApiError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError, RuntimeError):
        # A final COMMIT response can be lost. Verify the exact receipt once the session returns.
        if job is None or not await _confirmed(intake, job):
            raise
    return job


async def _confirmed(intake: PgIntake, job: Job) -> bool:
    with contextlib.suppress(*TRANSIENT):
        return await intake.confirmed(job)
    return False
