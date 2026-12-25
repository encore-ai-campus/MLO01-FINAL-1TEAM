"""PDF 에서 선으로 그린 표를 찾아 칸으로 나눔."""
from collections.abc import Iterator
from typing import Any

from pdfplumber.table import Table, merge_edges

from rag_pipeline.convert.blocks import Block, Cell, plain

SNAP = 3  # 이만큼 떨어진 선은 같은 자리로 봄(도구의 기본값)


def find_tables(page: Any) -> list[Table]:
    """칸이 둘 넘는 표만. 칸 하나짜리 상자는 글로 읽음."""
    return [found for found in page.find_tables({"explicit_vertical_lines": list(_open_sides(page.edges))}) if len(found.cells) > 1]


def _open_sides(edges: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """왼쪽 · 오른쪽 선을 긋지 않은 표의 옆선. 없으면 바깥 열이 표에서 떨어져 나감.
    가로선 둘이 같은 폭이고 그 사이를 잇는 세로선이 안쪽에 있을 때만 표로 봄."""
    straight = [edge for edge in edges if edge["orientation"]]  # 비스듬한 선에는 방향이 없음
    merged = merge_edges(straight, SNAP, SNAP, SNAP, SNAP)
    across = sorted((edge for edge in merged if edge["orientation"] == "h"), key=lambda edge: edge["top"])
    down = [edge for edge in merged if edge["orientation"] == "v"]
    rows = [(upper, lower) for upper, lower in zip(across, across[1:]) if _same_width(upper, lower) and any(_divides(edge, upper, lower) for edge in down)]
    for upper, lower in rows:
        for x in (upper["x0"], upper["x1"]):
            yield {"object_type": "line", "orientation": "v", "x0": x, "x1": x, "top": upper["top"], "bottom": lower["top"],
                   "width": 0, "height": lower["top"] - upper["top"]}


def _same_width(upper: dict[str, Any], lower: dict[str, Any]) -> bool:
    return max(abs(upper["x0"] - lower["x0"]), abs(upper["x1"] - lower["x1"])) <= SNAP


def _divides(edge: dict[str, Any], upper: dict[str, Any], lower: dict[str, Any]) -> bool:
    """세로선 `edge` 가 두 가로선 사이를 안쪽에서 잇는지."""
    return upper["x0"] < edge["x0"] < upper["x1"] and edge["top"] - SNAP <= upper["top"] < lower["top"] <= edge["bottom"] + SNAP


def cells_of(found: Table, gap: float) -> list[Cell]:
    """선으로 그린 표 → 칸. 합친 칸은 차지한 줄과 열을 자리로 셈."""
    tops = sorted({cell[1] for cell in found.cells})
    lefts = sorted({cell[0] for cell in found.cells})
    texts = {cell: text or "" for row, values in zip(found.rows, found.extract(x_tolerance_ratio=gap)) for cell, text in zip(row.cells, values) if cell}
    return [Cell(tops.index(top), lefts.index(x0), sum(top <= y < bottom for y in tops), sum(x0 <= x < x1 for x in lefts),
                 [Block(plain(texts.get((x0, top, x1, bottom), "")))]) for x0, top, x1, bottom in sorted(found.cells, key=lambda c: (c[1], c[0]))]
