"""표에 든 글자가 어느 열의 것인지. 열의 이름은 그 표의 첫 줄에 있음(변환기도 여러 줄 머리를 첫 줄에 접음, `convert/tables.py`).
첫 줄이 표의 제목 한 칸이면 그 아래 줄."""
import re
from bisect import bisect_right
from functools import cached_property
from typing import NamedTuple

from rag_shared.set_apart import closed_up

_BAR = re.compile(r"(?<!\\)\|")
_RULE = re.compile(r"[\s|:-]+")  # 머리와 값을 나누는 줄
_LONG_NUMBER = re.compile(r"\d[\d-]{7,}")  # 이런 수가 든 줄은 이름이 아니라 값
_NAME_CHARS = 80  # 이보다 긴 칸은 이름이 아니라 글이라 앞만 봄
_NAMES = 200  # 변환기가 만드는 표의 열도 여기까지(`convert/tables.py`)
_NO_NAME = frozenset(("", "번호"))  # 옆으로 합친 머리의 뒤 열: 이름이 비거나, 둘째 줄의 말만 남음(`계좌 은행 | 번호`)


class Column(NamedTuple):
    name: str  # 표 밖이거나 어느 열인지 모르면 빈 글
    words: str  # 낱말을 찾을 글: 열의 이름, 모르면 첫 줄


OUTSIDE = Column("", "")


def _read_cells(line: str) -> tuple[list[str], int]:
    if "\\|" in line:
        cells = [closed_up(s) if (s := cell[:_NAME_CHARS].strip(" \t*")) else "" for cell in _BAR.split(line)]
        return cells, sum(map(bool, cells))
    trimmed = line.rstrip(" \t|")
    head = trimmed.split("|") if trimmed else []
    cells = [closed_up(s) if (s := cell[:_NAME_CHARS].strip(" \t*")) else "" for cell in head]
    return cells + [""] * (line.count("|") + 1 - len(cells)), sum(map(bool, cells))


def _read(line: str, title: list[str]) -> tuple[list[str], list[str]]:
    """아직 이름을 못 본 표의 한 줄 → (이름의 칸들, 제목의 칸들). 제목 바로 아래가 값이면 제목을 이름으로 씀. 벌어진 글자(`계 좌 번 호`)는 붙임."""
    if _RULE.fullmatch(line):
        return [], title
    cells, filled = _read_cells(line)
    if filled <= 1:  # 한 열인 표도 여기로 옴: 첫 줄이 제목이면서 이름
        return [], title if any(title) else cells
    return (title if title and _LONG_NUMBER.search(line) else cells), title


class ColumnNames:
    """글 하나의 표들. 표와 줄은 처음 물을 때 한 번만 나눔: 번호마다 나누면 번호가 많은 줄에서 길이의 제곱만큼 걸림."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._bars: dict[int, list[int]] = {}  # 줄 → 칸을 나누는 자리

    @cached_property
    def _lines(self) -> tuple[list[int], list[list[str]]]:
        """줄마다 (시작 자리, 그 표의 이름 줄의 칸들). 표 밖의 줄과 첫 줄은 칸이 없음."""
        starts, heads, at = [], [], 0
        names: list[str] = []
        title: list[str] = []
        for line in self._text.split("\n"):
            starts.append(at)
            at += len(line) + 1
            if "|" not in line:
                names, title = [], []
            heads.append(names or title)
            if not names and "|" in line:
                names, title = _read(line, title)
        return starts, heads

    def of(self, at: int) -> Column:
        starts, heads = self._lines
        line = bisect_right(starts, at) - 1
        if not (head := heads[line]):
            return OUTSIDE
        if line not in self._bars:
            end = starts[line + 1] if line + 1 < len(starts) else len(self._text)
            self._bars[line] = [m.start() for m in _BAR.finditer(self._text, starts[line], end)]
        bars = self._bars[line]
        name = head[bisect_right(bars, at)] if len(bars) + 1 == len(head) else ""  # 합친 칸으로 줄마다 칸 수가 다르면 어느 열인지 모름
        return Column("", " ".join(head[:_NAMES])) if name in _NO_NAME else Column(name, name)
