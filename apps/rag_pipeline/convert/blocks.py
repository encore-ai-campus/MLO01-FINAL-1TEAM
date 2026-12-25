"""변환기가 내는 글의 단위(문단 · 표)와, 표를 만드는 규칙. 형식과 관계없이 같음."""
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field

from rag_pipeline.convert.errors import ConvertError

MAX_COLUMNS = 200
MAX_CELLS = 200_000
IMAGE = "[그림]"
_INVISIBLE = dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\u2060\ufeff"))
_PLAIN = {**_INVISIBLE, **dict.fromkeys(map(ord, "\u00a0\u2007\u202f\u2002\u2003\u2009\u3000"), " "),
          **dict.fromkeys(map(ord, "\u2010\u2011"), "-"), ord("\u2028"): "\n", ord("\u000b"): "\n"}


@dataclass(frozen=True)
class Block:
    """문단 하나(`text`) 또는 표 하나(`rows`). `toc` 는 원본이 차례라고 밝힌 줄, `number` 는 글 앞에 붙은 자동 번호,
    `quoted` 는 조문 표에서 푼 옆 칸의 글(제목 규칙을 쓰지 않음)."""
    text: str = ""
    rows: tuple[tuple[str, ...], ...] | None = None
    toc: bool = False
    number: str = ""
    quoted: bool = False


@dataclass(frozen=True)
class Cell:
    row: int
    column: int
    rows: int
    columns: int
    blocks: list[Block]


@dataclass
class Inline:
    """읽고 있는 문단 하나: 글과, 문단 뒤에 놓을 것(글상자 · 표 · 각주)."""
    parts: list[str] = field(default_factory=list)
    later: list[Callable[[], list[Block]]] = field(default_factory=list)

    def finish(self, label: str = "", toc: bool = False) -> list[Block]:
        text = plain("".join(self.parts)).strip()
        blocks = [Block(label + text, toc=toc, number=label.strip())] if text else []
        for more in self.later:
            blocks += more()
        return blocks


def plain(text: str) -> str:
    """끊지 않는 하이픈과 빈칸은 보통 글자로, 보이지 않는 글자는 뺌. 나머지는 그대로."""
    return unicodedata.normalize("NFC", text).translate(_PLAIN)


def flat(blocks: list[Block]) -> str:
    """칸 하나에 넣을 한 줄짜리 글. 겹친 표도 글로 풀림."""
    parts = [" ".join(" ".join(row) for row in block.rows) if block.rows else block.text for block in blocks]
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def table(cells: list[Cell]) -> list[Block]:
    """칸들 → 표. 합친 칸은 값을 되풀이해 채우고, 칸이 하나뿐인 표는 문단으로 풂."""
    if len(cells) == 1:
        return cells[0].blocks
    if not cells:
        return []
    height = max(cell.row for cell in cells) + 1  # 적힌 합침 수가 아니라 실제로 있는 줄까지
    width = max(cell.column + cell.columns for cell in cells)
    if width > MAX_COLUMNS or height * width > MAX_CELLS:
        raise ConvertError("TOO_LARGE")
    grid = [[""] * width for _ in range(height)]
    for cell in cells:
        text = flat(cell.blocks)
        for row in grid[cell.row:cell.row + cell.rows]:
            row[cell.column:cell.column + cell.columns] = [text] * cell.columns
    # 칸이 하나도 시작하지 않는 줄과 열은 모양을 맞추려고 나눈 것이라 옆과 똑같음(한글의 서식 표는 열이 수십 개)
    down, across = {cell.row for cell in cells}, sorted({cell.column for cell in cells})
    rows = tuple(tuple(row[i] for i in across) for number, row in enumerate(grid) if number in down and any(row))
    return [Block(rows=rows)] if rows else []
