"""그림에서 글자 읽기: 포트와 실패 코드. 읽는 일은 따로 도는 회사 안의 서버가 하고(`client.py`), 그 서버의 말은 `wire.py` 만 앎.

그림과 읽은 글은 메모리에만 있음. 어떤 실패도 코드만 든 `ReadFailed` 로 나감: 처리하지 못한 예외는 uvicorn 이 글째로 찍으므로, 글이 든 예외를 밖으로 내지 않음.
"""
from contextlib import AbstractAsyncContextManager
from typing import Protocol

BUSY = "BUSY"  # 자리가 나지 않음
TIMEOUT = "TIMEOUT"
UNREACHABLE = "UNREACHABLE"  # 꺼짐 · 연결이 끊김
CERTIFICATE = "CERTIFICATE"  # 회사 인증서가 아니거나 이름이 다름
REFUSED = "REFUSED"  # 200 이 아닌 답. 다른 곳으로 가라는 답도(따라가지 않음)
BAD_ANSWER = "BAD_ANSWER"  # 약속한 모양이 아니거나 너무 긴 답
FAILURES = (BUSY, TIMEOUT, UNREACHABLE, CERTIFICATE, REFUSED, BAD_ANSWER)


class ReadFailed(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TextReader(Protocol):
    timeout_s: float

    def slot(self) -> AbstractAsyncContextManager[None]:
        """읽을 자리 하나. 그림을 메모리에 올리기 전에 잡음. 자리가 안 나면 `ReadFailed(BUSY)`."""

    async def read(self, image: bytes, media_type: str) -> list[str]:
        """줄의 목록(위에서 아래로). 실패는 `ReadFailed` 만."""

    async def close(self) -> None: ...
