"""칸 → 표. 합친 칸, 여러 줄 머리, 첫 줄에 적힌 별표 제목. 조문이 든 표는 `article_tables.py` 가 문단으로 풂."""
from dataclasses import replace

from rag_pipeline.convert.article_tables import articles_of, holds_articles
from rag_pipeline.convert.attached import find_attached
from rag_pipeline.convert.blocks import Block, Cell, flat
from rag_pipeline.convert.errors import ConvertError

MAX_COLUMNS = 200
MAX_CELLS = 200_000


def table(cells: list[Cell]) -> list[Block]:
    """칸이 하나뿐인 표는 문단으로 풂. `cells` 는 줄, 열의 차례."""
    if len(cells) <= 1:
        return [block for cell in cells for block in cell.blocks]
    if holds_articles(cells):
        return articles_of(cells)
    top = [cell for cell in cells if cell.row == cells[0].row]
    if len(top) == 1 and (name := _attached_name(top[0])):  # 서식의 첫 줄이 `[별지 제1호 서식]`
        return [*name, *table(cells[1:])]
    rows = _rows([replace(cell, row=cell.row - cells[0].row) for cell in cells])
    return [Block(text=" ".join(filter(None, (flat(cell.blocks) for cell in cells))), rows=rows)] if rows else []


def _attached_name(cell: Cell) -> list[Block]:
    """칸의 글 전체가 별표 제목이면 한 줄로(`[별지 1]` 과 이름이 두 문단), 첫 문단만 제목이면 그대로."""
    whole = Block(flat(cell.blocks))
    if find_attached(whole.text):
        return [whole]
    return cell.blocks if find_attached(next((block.text for block in cell.blocks if block.text), "")) else []


def _rows(cells: list[Cell]) -> tuple[tuple[str, ...], ...]:
    """세로로 합친 칸은 줄마다 되풀이하고, 가로로 합친 칸은 첫 칸에 한 번만. 빈 열과, 칸이 시작하지 않는 줄은 뺌."""
    height = max(cell.row for cell in cells) + 1  # 적힌 합침 수가 아니라 실제로 있는 줄까지
    width = max(cell.column for cell in cells) + 1
    if max(cell.column + cell.columns for cell in cells) > MAX_COLUMNS or height * width > MAX_CELLS:
        raise ConvertError("TOO_LARGE")
    grid = [[""] * width for _ in range(height)]
    for cell in cells:
        text = flat(cell.blocks)
        for row in grid[cell.row:cell.row + cell.rows]:
            row[cell.column] = text
    grid[0] = _folded_head(cells, grid[0])
    started = {cell.row for cell in cells}
    filled = [i for i in range(width) if any(row[i] for row in grid)]
    return tuple(tuple(row[i] for i in filled) for number, row in enumerate(grid) if number in started and any(row))


def _folded_head(cells: list[Cell], first: list[str]) -> list[str]:
    """머리가 여러 줄이면 첫 줄에 접음: 긴 표를 나눈 조각마다 되풀이되는 것은 첫 줄뿐(`chunk_split.py`).
    둘째 줄부터는 표에 그대로 둠. 없애면 글의 차례가 바뀌어 빠짐 검사에 걸림."""
    height = _head_height(cells)
    head = [cell for cell in cells if cell.row < height]
    return [" ".join(flat(cell.blocks) for cell in head if cell.column == i) for i in range(len(first))]


def _head_height(cells: list[Cell]) -> int:
    """첫 줄에 옆으로 합친 칸이 있고, 나머지는 모두 같은 줄 수만큼 내려오고, 합친 칸 아래가 모두 찬 표만 여러 줄.
    신청서처럼 왼쪽 이름만 세로로 합친 표는 한 줄."""
    top = [cell for cell in cells if cell.row == 0]
    height = max(cell.rows for cell in top)
    short = [cell for cell in top if cell.rows < height]
    under = [cell for cell in cells if 0 < cell.row < height]
    spread = bool(short) and all(cell.columns > 1 for cell in short)
    closed = all(cell.row + cell.rows <= height for cell in top + under) and max(cell.row for cell in cells) >= height
    return height if all((spread, closed, *(flat(cell.blocks) for cell in top + under))) else 1
