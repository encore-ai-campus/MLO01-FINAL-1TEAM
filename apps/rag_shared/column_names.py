"""표에 든 글자가 어느 열의 것인지. 열의 이름은 그 표의 첫 줄에 있음(변환기도 여러 줄 머리를 첫 줄에 접음, `convert/tables.py`)."""
import re
from bisect import bisect_right
from functools import cached_property
from typing import NamedTuple

_BAR = re.compile(r"(?<!\\)\|")
_NO_NAME = frozenset(("", "번호"))  # 옆으로 합친 머리의 뒤 열: 이름이 비거나, 둘째 줄의 말만 남음(`계좌 은행 | 번호`)


class Column(NamedTuple):
    name: str  # 표 밖이거나 어느 열인지 모르면 빈 글
    words: str  # 낱말을 찾을 글: 열의 이름, 모르면 첫 줄 전체


OUTSIDE = Column("", "")


class ColumnNames:
    """글 하나의 표들. 표는 처음 물을 때 한 번만 나눔."""

    def __init__(self, text: str) -> None:
        self._text = text

    @cached_property
    def _lines(self) -> tuple[list[int], list[list[str]]]:
        """줄마다 (시작 자리, 그 표의 첫 줄의 칸들). 표 밖의 줄과 첫 줄은 칸이 없음."""
        starts, heads, head, at = [], [], [], 0
        for line in self._text.split("\n"):
            is_row = "|" in line
            starts.append(at)
            heads.append(head if is_row else [])
            head = (head or _BAR.split(line)) if is_row else []
            at += len(line) + 1
        return starts, heads

    def of(self, at: int) -> Column:
        starts, heads = self._lines
        line = bisect_right(starts, at) - 1
        if not (head := heads[line]):
            return OUTSIDE
        before = len(_BAR.findall(self._text, starts[line], at))
        end = self._text.find("\n", at)
        after = len(_BAR.findall(self._text, at, end if end >= 0 else len(self._text)))
        name = head[before].strip(" \t*") if before + after + 1 == len(head) else ""  # 합친 칸으로 줄마다 칸 수가 다르면 어느 열인지 모름
        return Column("", " ".join(head)) if name in _NO_NAME else Column(name, name)
