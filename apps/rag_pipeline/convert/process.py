"""파일 하나를 별도 프로세스에서 바꿈. 다음 단계(워커)가 부르는 자리.

    done = await convert(data, "docx", Limits(max_pages=300, timeout_seconds=60))   # Converted(markdown, warnings)
    실패는 ConvertError.code — `DATA:CONVERT_*`. 다시 해도 같으므로 재시도하지 않음

스캔한 쪽은 프로세스가 내보낸 그림을 여기서 글자 읽기 서버에 보내고 읽은 글을 돌려줌(`Reading`). 그 서버의 실패는 `ReadFailed`.
"""
import asyncio
import json
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from rag_pipeline.convert.errors import FAILURES, FORMATS, OUT_OF_MEMORY, Converted, ConvertError, Limits
from rag_pipeline.convert.messages import BLOCKS, FILE, HEAD, PICTURE, dump_blocks
from rag_shared.policy_settings.scan import ScanPolicy
from rag_shared.text_reading import TextReader

_APPS = str(Path(__file__).resolve().parents[2])
# `-I` 는 환경 변수와 지금 폴더의 모듈을 읽지 않음. 앱의 자리만 직접 알려 줌
_START = f"import sys; sys.path.insert(0, {_APPS!r}); from rag_pipeline.convert.child import main; main()"
# DB 비밀번호 같은 워커의 환경을 넘기지 않음. 할당기가 스레드마다 주소 공간 64MB 를 잡으면 메모리 상한의 결과가 들쭉날쭉함
_ENV = {"LANG": "C.UTF-8", "PATH": os.defpath, "MALLOC_ARENA_MAX": "1"}
_ENDED = {-signal.SIGXCPU: "TIMEOUT", OUT_OF_MEMORY: "TOO_LARGE", -signal.SIGKILL: "TOO_LARGE"}  # SIGKILL 은 메모리가 모자라 운영체제가 끝낸 것


@dataclass(frozen=True)
class Reading:
    """스캔한 쪽을 읽는 법."""
    reader: TextReader
    max_pages: int
    timeout_seconds: int  # 문서 하나의 그림을 읽는 시간의 합. 바꾸는 시간(`Limits`)과 따로 셈
    ask_first: Callable[[], Awaitable[None]] | None = None  # 문서의 첫 그림을 보내기 바로 전에 한 번. 예외는 그대로 나감. 위의 시간에 들지 않음

    @classmethod
    def of(cls, reader: TextReader | None, policy: ScanPolicy) -> Self | None:
        """서버가 없거나 회사가 끄면 None: 스캔본은 `SCANNED` 로 실패."""
        return cls(reader, policy.max_pages, policy.timeout_seconds) if reader and policy.enabled else None

    async def read(self, picture: bytes) -> bytes:
        async with self.reader.slot():
            return dump_blocks(await self.reader.read(picture))


async def convert(data: bytes, kind: str, limits: Limits, reading: Reading | None = None) -> Converted:
    if kind not in FORMATS:
        raise ConvertError("FORMAT_MISMATCH")
    arguments = json.dumps([os.getpid(), kind, reading.max_pages if reading else 0, limits.max_pages, limits.timeout_seconds, limits.max_xml_bytes, limits.memory_bytes])
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", _START, arguments, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=_ENV, cwd="/")  # 표준 오류에는 문서의 글이 섞일 수 있음
    try:
        answer = await _talk(child, data, limits.timeout_seconds, reading)
    finally:  # 시간 초과 · 취소 · 읽지 못함
        if child.returncode is None:
            child.kill()
            await child.wait()
    return _result(child.returncode, answer)


async def _talk(child: asyncio.subprocess.Process, data: bytes, seconds: float, reading: Reading | None) -> bytes:
    """끝난 답. 그 사이에 온 그림은 읽어서 돌려줌."""
    kind, message, reading_seconds = FILE, data, reading.timeout_seconds if reading else 0
    ask_first = reading and reading.ask_first
    while True:
        (kind, message), seconds = await _within(seconds, _exchange(child, kind, message), ConvertError("TIMEOUT"))
        if kind != PICTURE:
            return message
        if ask_first:
            await ask_first()
            ask_first = None
        message, reading_seconds = await _within(reading_seconds, reading.read(message), ConvertError("SCAN_TIMEOUT"))
        kind = BLOCKS


async def _within[T](seconds: float, work: Awaitable[T], too_long: ConvertError) -> tuple[T, float]:
    """(결과, 남은 초)"""
    clock = asyncio.get_running_loop().time
    started = clock()
    try:
        async with asyncio.timeout(seconds):
            done = await work
    except TimeoutError:
        raise too_long from None
    return done, seconds - (clock() - started)


async def _exchange(child: asyncio.subprocess.Process, kind: bytes, message: bytes) -> tuple[bytes, bytes]:
    """하나를 보내고 하나를 받음. 답 없이 끝난 프로세스면 빈 것이고, 까닭은 끝 코드에 있음."""
    with suppress(ConnectionError):  # 받기 전에 끝남
        child.stdin.write(HEAD.pack(kind, len(message)))
        child.stdin.write(message)
        await child.stdin.drain()
    try:
        kind, size = HEAD.unpack(await child.stdout.readexactly(HEAD.size))
        received = await child.stdout.readexactly(size)
    except asyncio.IncompleteReadError:
        kind, received = b"", b""
    if kind != PICTURE:
        await child.wait()
    return kind, received


def _result(returncode: int, answer: bytes) -> Converted:
    if returncode != 0:
        raise ConvertError(_ENDED.get(returncode, "FAILED"))
    found = json.loads(answer)
    if (code := found.get("code")) is not None:
        raise ConvertError(code.removeprefix("DATA:CONVERT_") if code in FAILURES else "FAILED")
    return Converted(**(found | {"warnings": tuple(found["warnings"])}))
