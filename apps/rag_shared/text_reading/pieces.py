"""흩어진 글 조각과 자리 → 줄과 표. 표의 칸마다 글을 따로 돌려주는 모델(PP-OCRv5)의 답을 읽는 차례로 되돌림.

지어낸 스캔 40쪽 · 캡처 40장으로 정한 규칙(표의 칸 548개 가운데 546개가 제자리에 글자까지 맞음). 회사 정책이 아니라 읽기의 정확도를 정하는 값.
"""
import math
import statistics
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import accumulate, groupby

from rag_shared.text_reading import Block, Cell, Table, Text

WIDE = 8  # 폭이 높이의 이만큼을 넘는 조각만 기울기를 재는 데 씀
SAME_ROW = 0.5  # 가운데 높이의 차이가 낮은 쪽 높이의 이만큼 안이면 같은 줄
type Corners = Sequence[Sequence[float]]  # 왼쪽 위부터 시계 방향


@dataclass(frozen=True)
class Piece:
    text: str
    left: float
    top: float
    right: float
    bottom: float

    @property
    def middle(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def height(self) -> float:
        return self.bottom - self.top


type Row = list[Piece]  # 왼쪽부터


def blocks_of(found: Iterable[tuple[str, Corners]]) -> list[Block]:
    rows = _rows(_straight([(text, corners) for text, corners in found if text.strip()]))
    blocks: list[Block] = []
    for in_table, numbers in groupby(range(len(rows)), lambda number: _in_table(rows, number)):
        group = [rows[number] for number in numbers]
        if in_table and sum(len(row) > 1 for row in group) > 1:
            blocks.append(_table(group))
        else:
            blocks += map(_text, group)
    return blocks


def _text(row: Row) -> Text:
    box = row[0].left, min(piece.top for piece in row), max(piece.right for piece in row), max(piece.bottom for piece in row)
    return Text(" | ".join(piece.text for piece in row), "row" if len(row) > 1 else "line", box)


def _straight(found: list[tuple[str, Corners]]) -> Iterator[Piece]:
    """비스듬히 스캔한 쪽을 바로 세운 자리로."""
    turn = -statistics.median([_slope(corners) for _, corners in found if _is_wide(corners)] or [0.0])
    cos, sin = math.cos(turn), math.sin(turn)
    for text, corners in found:
        across, down = [x * cos - y * sin for x, y in corners], [x * sin + y * cos for x, y in corners]
        yield Piece(text, min(across), min(down), max(across), max(down))


def _is_wide(corners: Corners) -> bool:
    across, down = zip(*corners)
    return max(across) - min(across) > WIDE * (max(down) - min(down))


def _slope(corners: Corners) -> float:
    (x, y), (right, lower) = corners[:2]
    return math.atan2(lower - y, right - x)


def _rows(pieces: Iterable[Piece]) -> list[Row]:
    rows: list[Row] = []
    for piece in sorted(pieces, key=lambda piece: piece.middle):
        first = rows[-1][0] if rows else None
        if first and piece.middle - first.middle < SAME_ROW * min(piece.height, first.height):
            rows[-1].append(piece)
        else:
            rows.append([piece])
    return [sorted(row, key=lambda piece: piece.left) for row in rows]


def _in_table(rows: list[Row], number: int) -> bool:
    """조각이 둘 이상인 줄, 또는 그런 두 줄 사이에 걸친 이름표(세로로 합친 첫 칸)."""
    if len(rows[number]) > 1:
        return True
    if not 0 < number < len(rows) - 1:
        return False
    return all(len(row) > 1 and rows[number][0].right <= row[0].left for row in (rows[number - 1], rows[number + 1]))


def _table(rows: list[Row]) -> Table:
    """가로로 겹치는 조각끼리 한 열. 걸친 이름표는 위의 줄에서 시작해 두 줄을 차지함."""
    lefts = _columns(rows)
    texts: dict[tuple[int, int, int], list[str]] = {}
    for height, row in zip(accumulate(len(row) > 1 for row in rows), rows):
        for piece in row:
            place = height - 1, sum(left <= piece.left for left in lefts) - 1, 2 if len(row) == 1 else 1
            texts.setdefault(place, []).append(piece.text)
    return Table(tuple(Cell(*place, 1, " ".join(texts[place])) for place in sorted(texts)), guessed=True)


def _columns(rows: list[Row]) -> list[float]:
    """열마다의 왼쪽 끝."""
    lefts, reach = [], -math.inf
    for piece in sorted((piece for row in rows for piece in row), key=lambda piece: piece.left):
        if piece.left >= reach:
            lefts.append(piece.left)
        reach = max(reach, piece.right)
    return lefts
