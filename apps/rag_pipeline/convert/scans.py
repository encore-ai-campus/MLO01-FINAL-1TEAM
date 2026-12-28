"""글자가 없는 쪽 → 그림 한 장 → 읽은 글 → 줄과 표. 읽는 일은 부른 쪽(`Pictures.read`)이 하고, 이 프로세스에는 네트워크가 없음."""
import io
import math
import statistics
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

import pypdfium2
from PIL import Image, ImageChops

from rag_pipeline.convert import blocks as written
from rag_pipeline.convert.errors import Notices
from rag_pipeline.convert.pdf_lines import Line
from rag_pipeline.convert.pdf_tables import PageTable
from rag_pipeline.convert.pdf_text import MARGIN_SHARE
from rag_shared.cleanse import LABELS, find_pii
from rag_shared.text_reading import Block, Table, Text

# 글자 읽기에 널리 쓰는 해상도이고, 잰 스캔에서도 200 보다 나았음. 큰 종이는 화소의 끝에 맞춰 줄임(A4 는 그대로)
DPI, PIXELS_MAX = 300, 10_000_000
JPEG_QUALITY = 90
_AS_DIGITS = str.maketrans("OolISB", "001158")
NUMBERS = tuple(kind for kind in LABELS if kind != "salary")
STAMP_RED, STAMP_SHARE = 60, 0.0005  # 붉은색이 다른 색보다 이만큼 진한 화소가 쪽의 이만큼이면 도장이 있는 쪽


@dataclass(frozen=True)
class Pictures:
    max_pages: int
    read: Callable[[bytes], list[Block]]  # JPEG 한 장


@dataclass(frozen=True)
class _Picture:
    image: Image.Image
    scale: float  # 포인트마다의 화소

    @property
    def jpeg(self) -> bytes:
        out = io.BytesIO()
        self.image.save(out, "JPEG", quality=JPEG_QUALITY)
        return out.getvalue()

    @property
    def is_stamped(self) -> bool:
        red, green, blue = self.image.reduce(2).split()
        strong = ImageChops.subtract(red, ImageChops.lighter(green, blue)).histogram()[STAMP_RED:]
        return sum(strong) >= STAMP_SHARE * self.image.width * self.image.height / 4


class Scans:
    """PDF 하나의 스캔한 쪽들. 한 번에 한 쪽만 메모리에 둠."""

    def __init__(self, data: bytes, pictures: Pictures, notices: Notices) -> None:
        self._pdf, self._pictures, self._notices = pypdfium2.PdfDocument(data), pictures, notices
        self._pdf.init_forms()  # 양식 칸에 쓴 글도 그림에 나오게

    def read(self, number: int) -> list[Line | PageTable]:
        """그 쪽의 줄과 표(읽는 차례로). 그리지 못했거나 글이 없으면 빔."""
        try:
            picture = _draw(self._pdf[number - 1])
        except pypdfium2.PdfiumError:
            return []
        found = _cleaned(self._pictures.read(picture.jpeg))
        if found:
            self._tell(found, picture, number)
        return _items(found, picture)

    def _tell(self, found: list[Block], picture: _Picture, number: int) -> None:
        tables = [block for block in found if isinstance(block, Table)]
        self._notices.add("SCANNED_PAGE", 1, number)
        self._notices.add("CHART_READ", sum(table.chart for table in tables), number)
        self._notices.add("MAYBE_TABLE", sum(table.guessed for table in tables), number)
        self._notices.add("STAMP", picture.is_stamped, number)
        self._notices.is_unread |= picture.is_stamped  # `대외비` 도장을 못 읽었을 수 있음
        self._tell_misread("\n".join(_texts(found)), number)

    def _tell_misread(self, text: str, number: int) -> None:
        """숫자를 글자로 잘못 읽어(`9OO1O1-1234567`) 찾지 못할 번호: 헷갈리는 글자를 숫자로 바꾸면 늘어나는 만큼."""
        right, all_ = (Counter(one.kind for one in find_pii(read, kinds=NUMBERS)) for read in (text, text.translate(_AS_DIGITS)))
        for kind, count in (all_ - right).items():
            self._notices.add(f"PII_{kind.upper()}", count, number)


def _draw(page: pypdfium2.PdfPage) -> _Picture:
    width, height = page.get_size()
    scale = min(DPI / 72, math.sqrt(PIXELS_MAX / max(width * height, 1)))
    return _Picture(page.render(scale=scale).to_pil().convert("RGB"), scale)


def _cleaned(found: Iterable[Block]) -> list[Block]:
    """보이지 않는 글자와 짝 없는 서로게이트는 DB 에 넣지 못함. 글이 없는 블록은 뺌."""
    kept = []
    for block in found:
        if isinstance(block, Text):
            block = replace(block, text=_plain(block.text))
        else:
            block = replace(block, cells=tuple(replace(cell, text=_plain(cell.text)) for cell in block.cells))
        if any(_texts([block])):
            kept.append(block)
    return kept


def _plain(text: str) -> str:
    return "".join(filter(str.isprintable, written.plain(text))).strip()


def _texts(found: Iterable[Block]) -> list[str]:
    return [text for block in found for text in ([block.text] if isinstance(block, Text) else [cell.text for cell in block.cells])]


def _items(found: list[Block], picture: _Picture) -> list[Line | PageTable]:
    """글자 크기는 쪽마다 하나로 봄: 조각의 높이는 글자마다 조금씩 달라, 문장 속의 `제30조(…)` 가 제목이 됨."""
    size = statistics.median([block.box[3] - block.box[1] for block in found if isinstance(block, Text)] or [0.0]) / picture.scale
    height = picture.image.height / picture.scale
    return [_line(block, picture.scale, size, height) if isinstance(block, Text) else _table(block) for block in found]


def _line(text: Text, scale: float, size: float, height: float) -> Line:
    left, top, right, bottom = (at / scale for at in text.box)
    margin = height * MARGIN_SHARE
    return Line(text.text, left, right, top, bottom, size, space_after=False, in_margin=bottom < margin or top > height - margin, main_size=size, read=text.form)


def _table(table: Table) -> PageTable:
    """열의 왼쪽 선을 모르므로 앞뒤 쪽의 표와 잇지 않음(`lefts` 가 빔)."""
    return PageTable(0.0, [], [written.Cell(cell.row, cell.column, cell.rows, cell.columns, [written.Block(cell.text)]) for cell in table.cells], full=False)
