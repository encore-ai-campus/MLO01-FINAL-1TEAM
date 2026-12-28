"""표의 HTML → 칸. 답에서 온 표만 읽으므로 `table` 하나의 줄과 칸, 합친 칸(`rowspan` · `colspan`)만 봄."""
from html.parser import HTMLParser
from itertools import count

from rag_shared.text_reading import Cell

SPAN_MAX = 1000  # HTML 표준의 `colspan` 끝. 잘못 적힌 수가 메모리를 채우지 않게


class _Rows(HTMLParser):
    """줄마다 칸의 [글 조각, 줄 수, 열 수]."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[tuple[list[str], int, int]]] = []
        self._open: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.rows.append([])
        elif tag in ("td", "th"):
            self._open, found = [], dict(attrs)
            self.rows[-1].append((self._open, _span(found.get("rowspan")), _span(found.get("colspan"))))
        elif tag == "br":
            self.handle_data(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th"):
            self._open = None

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._open.append(data)


def _span(written: str | None) -> int:
    return min(max(int(written or 1), 1), SPAN_MAX)


def cells_of(html: str) -> tuple[Cell, ...]:
    """위에서 내려온 합친 칸이 차지한 열은 건너뜀. 줄 밖의 칸처럼 모양이 다르면 예외."""
    reader = _Rows()
    reader.feed(html)
    reader.close()
    cells, taken_until = [], {}  # 열 → 위의 칸이 차지한 끝 줄
    for row, found in enumerate(reader.rows):
        column = 0
        for parts, rows, columns in found:
            column = next(place for place in count(column) if taken_until.get(place, 0) <= row)
            rows = min(rows, len(reader.rows) - row)
            cells.append(Cell(row, column, rows, columns, " ".join("".join(parts).split())))
            taken_until.update(dict.fromkeys(range(column, column + columns), row + rows))
            column += columns
    return tuple(cells)
