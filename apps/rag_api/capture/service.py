"""그림 한 장을 받아 글로. 읽을 자리를 잡은 뒤에야 본문을 메모리에 올림."""
import asyncio
import logging
import time
from collections.abc import Collection
from dataclasses import dataclass

from fastapi import Request
from starlette.requests import ClientDisconnect

from rag_api.capture.image import NotAnImage, check_image
from rag_api.capture.words import as_lines, error_codes, shown_lines
from rag_api.contracts.capture import CaptureText
from rag_shared import metrics
from rag_shared.errors import ApiError
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.text_reading import Block, ReadFailed, TextReader

log = logging.getLogger(__name__)
NOT_RECEIVED, NOT_AN_IMAGE = "NOT_RECEIVED", "NOT_AN_IMAGE"


@dataclass(frozen=True)
class Capture:
    reader: TextReader
    media_type: str
    code_prefixes: Collection[str]
    pii: InputPiiPolicy


async def _receive(request: Request, limit_s: float) -> bytes:
    """`Request.body` 는 메모리에만 모음. 폼으로 풀면 1MB 부터 임시 파일이 됨."""
    try:
        async with asyncio.timeout(limit_s):  # 느리게 보내는 사람이 자리를 쥐고 있지 않게
            return await request.body()
    except (TimeoutError, ClientDisconnect):
        raise ReadFailed(NOT_RECEIVED) from None


async def _read(request: Request, capture: Capture) -> list[Block]:
    async with capture.reader.slot():
        image = await _receive(request, capture.reader.timeout_s)
        check_image(image, capture.media_type)
        return await capture.reader.read(image)


async def read_capture(request: Request, capture: Capture, trace_id: str) -> CaptureText:
    started = time.monotonic()
    try:
        read = await _read(request, capture)
    except NotAnImage as exc:
        metrics.capture_ended(NOT_AN_IMAGE)
        raise ApiError(422, "VALIDATION_FAILED", str(exc)) from None
    except ReadFailed as exc:
        metrics.capture_ended(exc.code)
        log.warning("캡처의 글자를 읽지 못함: %s", exc.code,
                    extra={"event": "capture.failed", "code": exc.code, "duration_ms": round((time.monotonic() - started) * 1000)})
        raise ApiError(503, "SERVICE_UNAVAILABLE", "지금은 캡처에서 글자를 읽지 못합니다. 글로 물어봐 주세요.") from None
    metrics.capture_ended("read")
    lines = shown_lines(as_lines(read), capture.pii, trace_id)
    return CaptureText(lines=lines, error_codes=error_codes(lines, capture.code_prefixes), trace_id=trace_id)
