"""그림에서 글자 읽기: 포트와 실패 코드. 읽는 일은 따로 도는 회사 안의 서버가 하고(`client.py`), 그 서버의 말은 `wire.py` 만 앎.

그림과 읽은 글은 메모리에만 있음. 어떤 실패도 코드만 든 `ReadFailed` 로 나감: 처리하지 못한 예외는 uvicorn 이 글째로 찍으므로, 글이 든 예외를 밖으로 내지 않음.
"""
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Literal, Protocol

BUSY = "BUSY"  # 자리가 나지 않음
TIMEOUT = "TIMEOUT"
UNREACHABLE = "UNREACHABLE"  # 꺼짐 · 연결이 끊김
CERTIFICATE = "CERTIFICATE"  # 회사 인증서가 아니거나 이름이 다름
SERVER_ERROR = "SERVER_ERROR"  # 5xx
REFUSED = "REFUSED"  # 그 밖에 200 이 아닌 답. 다른 곳으로 가라는 답도(따라가지 않음)
BAD_ANSWER = "BAD_ANSWER"  # 약속한 모양이 아니거나 너무 긴 답
FAILURES = (BUSY, TIMEOUT, UNREACHABLE, SERVER_ERROR, CERTIFICATE, REFUSED, BAD_ANSWER)
PASSING = frozenset((BUSY, TIMEOUT, UNREACHABLE, SERVER_ERROR))  # 잠시 뒤에 다시 할 만한 것. 나머지는 고쳐야 함


class ReadFailed(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    @property
    def job_code(self) -> str:
        """작업에 남길 이름(pipeline.md §4.6): 답이 없거나 5xx 면 다시 하고, 설정이나 답의 규격이 틀리면 다시 하지 않음."""
        return f"{'TEMP' if self.code in PASSING else 'OPS'}:TEXT_READING_{self.code}"


type Box = tuple[float, float, float, float]  # 그림에서의 왼쪽 · 위 · 오른쪽 · 아래(화소)


@dataclass(frozen=True)
class Text:
    """`line` 은 줄 하나, `row` 는 떨어져 있던 조각을 ` | ` 로 이은 줄(표의 한 줄일 수 있음), `paragraph` 는 줄이 아니라 문단째로 온 글."""
    text: str
    form: Literal["line", "row", "paragraph"] = "line"
    box: Box = field(default=(0.0, 0.0, 0.0, 0.0), compare=False)


@dataclass(frozen=True)
class Cell:
    """표의 칸 하나. `rows` · `columns` 는 합친 칸이 차지한 수."""
    row: int
    column: int
    rows: int
    columns: int
    text: str


@dataclass(frozen=True)
class Table:
    cells: tuple[Cell, ...]  # 줄, 열의 차례
    guessed: bool = False  # 표라고 온 것이 아니라 조각의 자리로 세움
    chart: bool = False  # 그래프에서 읽은 값


type Block = Text | Table


class TextReader(Protocol):
    timeout_s: float

    def slot(self) -> AbstractAsyncContextManager[None]:
        """읽을 자리 하나. 그림을 메모리에 올리기 전에 잡음. 자리가 안 나면 `ReadFailed(BUSY)`."""

    async def read(self, image: bytes) -> list[Block]:
        """PNG · JPEG 그림 한 장의 글과 표(읽는 차례로). 실패는 `ReadFailed` 만."""

    async def check(self) -> None:
        """그림 없이, 서버가 답하는지. 답하지 않으면 `ReadFailed`."""

    async def close(self) -> None: ...
