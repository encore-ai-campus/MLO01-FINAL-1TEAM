"""조문이 든 표를 조문마다의 문단으로 풂. 고용노동부 표준취업규칙이 `조문 | 작성 시 착안사항` 의 두 열 표.

표 그대로 두면 "연차 15일"이 든 조각에 조문의 이름이 없습니다. 신구 대비표 · 금액표 · 표로 만든 차례는 풀지 않습니다.
"""
import re
from collections.abc import Iterator

from rag_pipeline.convert.blocks import Block, Cell, flat
from rag_pipeline.convert.headings import Heading, find_heading

MIN_ARTICLES = 3
IN_ORDER = 0.8  # 이웃한 조 번호가 같거나 하나 느는 몫. 같은 번호의 대안 조문과 부칙의 제1조를 받음
_COMPARED = re.compile(r"현\s*행|종\s*전|개\s*정|변\s*경\s*[전후]|신\s*[·ㆍ]?\s*구")  # 풀면 옛 규정이 조문의 본문이 됨
_SAID = re.compile(r"[^\d\s.·-]")  # 쪽 번호가 아닌 글


def holds_articles(cells: list[Cell]) -> bool:
    lead = [cell for cell in cells if cell.column == 0]
    beside = [cell for cell in cells if cell.column > 0]
    named = [cell for cell in lead if _starts_article(cell)]
    if len(named) < MIN_ARTICLES or not beside:
        return False
    if any(map(_starts_article, beside)):
        return False
    if any(_COMPARED.search(flat(cell.blocks)) for cell in cells if cell.row < named[0].row):
        return False
    return _in_order([heading for cell in lead for heading in _articles(cell)]) and _says_something(named, beside)


def _in_order(headings: list[Heading]) -> bool:
    numbers = [int(re.match(r"제(\d+)", heading.title)[1]) for heading in headings]
    steps = [after - before for before, after in zip(numbers, numbers[1:])]
    return sum(step in (0, 1) for step in steps) >= IN_ORDER * len(steps)


def _says_something(named: list[Cell], beside: list[Cell]) -> bool:
    """조문 줄의 절반 넘게 본문이나 설명이 있는지. 제목과 쪽 번호뿐이면 차례."""
    told = {cell.row for cell in beside if _SAID.search(flat(cell.blocks))}
    return sum(cell.row in told or _has_body(cell) for cell in named) * 2 > len(named)


def _has_body(cell: Cell) -> bool:
    return len(_lines(cell)) > 1 or bool(_articles(cell)[0].rest)


def articles_of(cells: list[Cell]) -> list[Block]:
    """줄마다 첫 칸의 글(제목은 있는 규칙이 가름), 이어서 옆 칸의 글을 `[열 제목] …` 으로."""
    lead = {cell.row: cell for cell in cells if cell.column == 0}
    begin = min(row for row, cell in lead.items() if _is_title(cell))
    heads = [cell for cell in cells if cell.row < begin and flat(cell.blocks)]
    names = [cell for cell in heads if cell.row == heads[-1].row]  # 머리와 첫 조문 사이에 빈 줄이 있는 표가 있음
    blocks = [Block(" · ".join(flat(cell.blocks) for cell in heads if cell.row == row), quoted=True) for row in sorted({cell.row for cell in heads})]
    beside = _beside(cells)
    for row in range(begin, max(cell.row for cell in cells) + 1):
        own = lead.get(row)
        titles = [heading.title.split("(")[0] for heading in _articles(own)] if own else []
        blocks += own.blocks if own else []
        for cell in (cell for cell in beside.get(row, []) if cell.row == row or titles):  # 여러 조문에 걸쳐 합친 칸은 조문마다 되풀이
            blocks += _quoted(cell, names, list(dict.fromkeys(titles)))
    return blocks


def _beside(cells: list[Cell]) -> dict[int, list[Cell]]:
    """줄마다 걸친 옆 칸. 줄마다 표 전체를 훑지 않게 한 번에 나눠 둠."""
    height, rows = max(cell.row for cell in cells) + 1, {}
    for cell in (cell for cell in cells if cell.column > 0):
        for row in range(cell.row, min(cell.row + cell.rows, height)):
            rows.setdefault(row, []).append(cell)
    return rows


def _quoted(cell: Cell, names: list[Cell], titles: list[str]) -> Iterator[Block]:
    """문단마다 열 제목을 붙임: 긴 설명이 나뉜 조각에서도 조문의 본문과 갈리게."""
    whose = f"({' · '.join(titles)})" if len(titles) > 1 else ""
    label = " ".join(filter(None, (_column_name(cell, names), whose)))
    for block in cell.blocks:
        if block.rows is not None:
            yield block
        elif block.text.strip():
            yield Block((f"[{label}] " if label else "") + " ".join(block.text.split("\n")), quoted=True)


def _column_name(cell: Cell, names: list[Cell]) -> str:
    """가장 많이 겹치는 머리 칸. 한글은 줄마다 열 번호가 다를 수 있음."""
    def shared(name: Cell) -> int:
        return min(name.column + name.columns, cell.column + cell.columns) - max(name.column, cell.column)

    others = [name for name in names if name.column > 0]
    if len(others) > 1:
        others = [name for name in others if shared(name) > 0]
    return flat(max(others, key=shared).blocks).strip("() ") if others else ""


def _lines(cell: Cell) -> list[str]:
    return [line for block in cell.blocks if block.rows is None for line in block.text.split("\n") if line.strip()]


def _articles(cell: Cell) -> list[Heading]:
    return [found for line in _lines(cell) if (found := find_heading(line)) and found.level is None]


def _starts_article(cell: Cell) -> bool:
    return any(found is not None and found.level is None for found in map(find_heading, _lines(cell)[:1]))


def _is_title(cell: Cell) -> bool:
    return any(find_heading(line) for line in _lines(cell)[:1])
