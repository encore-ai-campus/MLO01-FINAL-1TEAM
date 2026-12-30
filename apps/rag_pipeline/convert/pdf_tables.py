"""PDF 에서 선으로 그린 표를 찾아 칸으로 나누고, 쪽을 넘어간 표를 이음."""
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from itertools import takewhile
from typing import Any

from pdfplumber.table import Table, merge_edges

from rag_pipeline.convert.blocks import Block, Cell, flat
from rag_pipeline.convert.pdf_lines import Line

PAGE_FULL = 0.8  # 표의 아래가 쪽 높이의 이만큼을 넘으면 쪽 끝까지 찬 표. 실물에서 이어진 표는 0.89 안팎
SNAP = 3  # 이만큼 떨어진 선은 같은 자리로 봄(도구의 기본값)
type Box = tuple[float, float, float, float]


@dataclass
class PageTable:
    top: float
    lefts: list[float]  # 열마다의 왼쪽 선
    cells: list[Cell]  # 줄의 차례
    full: bool = True  # 쪽 아래까지 참


def find_tables(page: Any) -> list[Table]:
    """칸이 둘 넘는 표만. 칸 하나짜리 상자는 글로 읽음."""
    return [found for found in page.find_tables({"explicit_vertical_lines": list(_open_sides(page.edges))}) if len(found.cells) > 1]


def _open_sides(edges: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """왼쪽 · 오른쪽 선을 긋지 않은 표의 옆선. 없으면 바깥 열이 표에서 떨어져 나감.
    폭이 같은 가로선끼리 짝지음: 합친 칸 때문에 그 사이에 짧은 선이 있을 수 있음."""
    straight = [edge for edge in edges if edge["orientation"]]  # 비스듬한 선에는 방향이 없음
    merged = merge_edges(straight, SNAP, SNAP, SNAP, SNAP)
    across = sorted((edge for edge in merged if edge["orientation"] == "h"), key=lambda edge: edge["top"])
    down = [edge for edge in merged if edge["orientation"] == "v"]
    for i, upper in enumerate(across):
        lower = _next_line(upper, across[i + 1:])
        if lower is None or not any(_divides(edge, upper, lower) for edge in down):
            continue
        yield from ({"object_type": "line", "orientation": "v", "x0": x, "x1": x, "top": upper["top"], "bottom": lower["top"],
                     "width": 0, "height": lower["top"] - upper["top"]} for x in (upper["x0"], upper["x1"]))


def _next_line(upper: dict[str, Any], below: list[dict[str, Any]]) -> dict[str, Any] | None:
    """아래에서 처음 나오는 같은 폭의 가로선. 그 전에 표의 폭을 벗어난 선이 있으면 다른 표."""
    for edge in below:
        if max(abs(upper["x0"] - edge["x0"]), abs(upper["x1"] - edge["x1"])) <= SNAP:
            return edge
        if edge["x0"] < upper["x0"] - SNAP or edge["x1"] > upper["x1"] + SNAP:
            return None
    return None


def _divides(edge: dict[str, Any], upper: dict[str, Any], lower: dict[str, Any]) -> bool:
    """세로선 `edge` 가 두 가로선 사이를 안쪽에서 잇는지."""
    return upper["x0"] < edge["x0"] < upper["x1"] and edge["top"] - SNAP <= upper["top"] < lower["top"] <= edge["bottom"] + SNAP


def page_table(found: Table, text_in: Callable[[Box], str]) -> PageTable:
    """합친 칸은 차지한 줄과 열을 자리로 셈."""
    tops = sorted({cell[1] for cell in found.cells})
    lefts = sorted({cell[0] for cell in found.cells})
    cells = [Cell(tops.index(box[1]), lefts.index(box[0]), sum(box[1] <= y < box[3] for y in tops), sum(box[0] <= x < box[2] for x in lefts), [Block(text_in(box))])
             for box in sorted(found.cells, key=lambda box: (box[1], box[0]))]
    return PageTable(found.bbox[1], lefts, cells, found.bbox[3] >= float(found.page.height) * PAGE_FULL)


def join_tables(pages: list[list[Line | PageTable]]) -> list[list[Line | PageTable]]:
    """쪽 아래까지 찬 표와 다음 쪽 첫머리의 표가 같은 열이면 하나로. 쪽이 남았으면 거기서 끝난 표."""
    joined: list[list[Line | PageTable]] = []
    last: PageTable | None = None
    for page in pages:
        goes_on = bool(page) and _goes_on(last, page[0])
        if goes_on:
            _extend(last, page[0])
            page = page[1:]
        joined.append(page)
        if page or not goes_on:
            last = page[-1] if page and isinstance(page[-1], PageTable) else None
    return joined


def _goes_on(last: PageTable | None, following: Line | PageTable) -> bool:
    if last is None or not last.full:
        return False
    if not isinstance(following, PageTable) or len(last.lefts) != len(following.lefts):
        return False
    return all(abs(a - b) <= SNAP for a, b in zip(last.lefts, following.lefts))


def _extend(last: PageTable, following: PageTable) -> None:
    height, more = last.cells[-1].row + 1, following.cells[-1].row + 1
    again = _repeated_head(_texts(last, more), _texts(following, more))
    last.full = following.full
    last.cells += [replace(cell, row=cell.row - again + height) for cell in following.cells if cell.row >= again]


def _repeated_head(first: list[list[tuple[int, str]]], following: list[list[tuple[int, str]]]) -> int:
    """다음 쪽에서 되풀이한 머리 줄의 수. 표 전체가 같으면(쪽마다 같은 서식) 머리가 아님."""
    same = 0
    for one, other in zip(first, following):
        if one != other or not any(text for _, text in one):
            break
        same += 1
    return same if same < len(following) else 0


def _texts(table: PageTable, height: int) -> list[list[tuple[int, str]]]:
    """앞의 `height` 줄. 이어 온 긴 표를 쪽마다 처음부터 끝까지 읽지 않게."""
    rows: list[list[tuple[int, str]]] = [[] for _ in range(height)]
    for cell in takewhile(lambda cell: cell.row < height, table.cells):
        rows[cell.row].append((cell.column, flat(cell.blocks)))
    return rows
