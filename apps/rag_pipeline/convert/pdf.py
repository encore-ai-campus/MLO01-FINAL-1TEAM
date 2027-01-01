"""PDF → 문단과 표. 도구가 준 글자밖에 없어 빠짐을 알 수 없으므로, 의심되는 쪽은 `pdf_checks.py` 가 알림.

글자가 없는 쪽(스캔본)은 `scans.py` 가 그림으로 읽음. 다른 쪽을 모두 읽은 뒤에 읽어, 너무 많으면 한 장도 읽지 않고 멈춤.
"""
import io
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Any

import pdfplumber
from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect
from pdfplumber.page import Page
from pypdfium2 import PdfiumError

from rag_pipeline.convert.blocks import Block, flat
from rag_pipeline.convert.copy_ban import check_pages
from rag_pipeline.convert.errors import ConvertError, Limits, Notices
from rag_pipeline.convert.pdf_checks import Look, check_page, check_text
from rag_pipeline.convert.pdf_lines import Line, join_lines, without_margins
from rag_pipeline.convert.pdf_tables import Box, PageTable, find_tables, join_tables, page_table
from rag_pipeline.convert.pdf_text import MARGIN_SHARE, cell_text, lines_of, readable
from rag_pipeline.convert.scans import Pictures, Scans
from rag_pipeline.convert.tables import table


@dataclass
class _Page:
    lines: list[Line]
    tables: list[PageTable]
    look: Look
    read: list[Line | PageTable] | None = None  # 그림에서 읽은 쪽이면 읽은 차례
    margin_lines: list[Line] = field(default_factory=list)

    @property
    def is_scan(self) -> bool:
        """글자가 없거나, 쪽을 덮은 그림 밖에는 머리글 · 바닥글 자리의 글(문서 번호 · 쪽 번호)뿐."""
        return self.look.unread or all((self.look.covered, not self.tables, *(line.in_margin for line in self.lines)))

    def in_order(self, kept: list[Line]) -> list[Line | PageTable]:
        """`kept` 는 머리글 · 쪽 번호를 뺀 줄."""
        if self.read is None:
            return sorted([*kept, *self.tables], key=lambda item: item.top)
        stay = {id(line) for line in kept}
        return [item for item in self.read if isinstance(item, PageTable) or id(item) in stay]


def _check_copying(pdf: pdfplumber.PDF, limits: Limits) -> None:
    """글 추출을 막아 둔 파일."""
    if limits.copy_ban is not None and not pdf.doc.is_extractable:
        raise ConvertError("COPY_FORBIDDEN")


def read_pdf(data: bytes, limits: Limits, notices: Notices, pictures: Pictures | None = None) -> list[Block]:
    words = limits.copy_ban or ()
    try:
        with pdfplumber.open(io.BytesIO(data), pages=range(1, limits.max_pages + 2)) as pdf:
            _check_copying(pdf, limits)
            pages = list(_pages(pdf, limits.max_pages, notices))
    except (ConvertError, RecursionError):
        raise
    except Exception as e:  # noqa: BLE001  깨진 PDF 에서 도구가 내는 예외는 정해져 있지 않음
        causes = list(_causes(e))
        if any(isinstance(cause, MemoryError) for cause in causes):  # 도구가 감싸 내므로 풀어서 봄
            raise MemoryError from None
        raise ConvertError("ENCRYPTED" if any(isinstance(cause, (PDFPasswordIncorrect, PDFEncryptionError)) for cause in causes) else "BROKEN") from None
    check_pages([[*page.lines, *page.margin_lines] for page in pages], words)  # 그림을 읽기 전에. 스캔본에 찍힌 글자는 읽은 글로 바뀌며 빠짐
    if pictures:
        pages = _with_scans(data, pages, pictures, notices)
        check_pages([[*page.lines, *page.margin_lines] for page in pages], words)
    _note_pictures(pages, notices)
    kept, removed = without_margins([page.lines for page in pages])
    for number, lines in enumerate(kept, 1):
        notices.add("MAYBE_TABLE", sum(line.read == "row" for line in lines), number)
    notices.add("MARGIN_LINE", len(removed))
    notices.left_out += [line.text for line in removed]
    notices.is_unread |= any(page.look.unread for page in pages)
    if not any(lines or page.tables for lines, page in zip(kept, pages) if not page.look.unread):  # 도장이나 문서 번호뿐인 스캔본도
        raise ConvertError("SCANNED" if any(page.look.unread or page.look.pictured for page in pages) else "EMPTY")
    joined = join_tables([page.in_order(lines) for lines, page in zip(kept, pages)])
    return list(join_lines([[block for item in page for block in _finished(item)] for page in joined]))


def _with_scans(data: bytes, pages: list[_Page], pictures: Pictures, notices: Notices) -> list[_Page]:
    if sum(page.is_scan for page in pages) > pictures.max_pages:
        raise ConvertError("SCAN_TOO_MANY_PAGES")
    if not any(page.is_scan for page in pages):
        return pages
    try:
        scans = Scans(data, pictures, notices)
    except PdfiumError:  # 글자는 읽혔지만 그릴 수 없는 파일
        return pages
    return [_read_scan(page, scans.read(number)) if page.is_scan else page for number, page in enumerate(pages, 1)]


def _read_scan(page: _Page, found: list[Line | PageTable]) -> _Page:
    """그림에 함께 나온 쪽의 글자(도장 · 문서 번호)는 두 번 넣지 않음. 읽은 것이 없으면 앞과 같음."""
    if not found:
        return page
    return _Page([item for item in found if isinstance(item, Line)], [item for item in found if isinstance(item, PageTable)], replace(page.look, unread=False), found)


def _note_pictures(pages: list[_Page], notices: Notices) -> None:
    for number, page in enumerate(pages, 1):
        if page.read is None:
            notices.add("UNREAD_PAGE", page.look.unread, number)
            notices.add("OCR_LAYER", page.look.covered and not page.look.unread, number)


def _causes(e: BaseException | None) -> Iterator[BaseException]:
    """예외와, 그 안에 감싸인 것들."""
    while isinstance(e, BaseException):
        yield e
        e = e.args[0] if e.args and isinstance(e.args[0], BaseException) else e.__context__


def _pages(pdf: pdfplumber.PDF, max_pages: int, notices: Notices) -> Iterator[_Page]:
    if len(pdf.pages) > max_pages:
        raise ConvertError("TOO_MANY_PAGES")
    for page in pdf.pages:
        yield _read_page(page, notices)
        page.close()  # 읽은 쪽의 글자와 선을 놓아 줌. 두면 쪽수만큼 메모리가 늚


def _read_page(page: Page, notices: Notices) -> _Page:
    look = check_page(page, notices)
    chars, found = readable(page.chars), find_tables(page)
    inside: dict[Box | None, list[dict[str, Any]]] = {None: []}
    boxes = [box for one in found for box in one.cells]
    for char in chars:
        inside.setdefault(_box_of(char, boxes), []).append(char)
    lines = lines_of(inside[None], float(page.height))
    check_text(page, chars, lines, notices)
    beside = sum(one.bbox[1] <= (line.top + line.bottom) / 2 <= one.bbox[3] for one in found for line in lines)
    notices.add("TEXT_BESIDE_TABLE", beside, page.page_number)  # 선 밖의 글은 표의 줄과 떨어져 뒤섞일 수 있음
    tables = [page_table(one, lambda box: cell_text(inside.get(box, []))) for one in found]
    margin_lines = [line for raw, built in zip(found, tables) for line in _table_margin_lines(raw, built, float(page.height))]
    return _Page(lines, tables, look, margin_lines=margin_lines)


def _table_margin_lines(raw: Any, built: PageTable, height: float) -> list[Line]:
    margin = height * MARGIN_SHARE
    top, bottom = raw.bbox[1], raw.bbox[3]
    if not (bottom < margin or top > height - margin > 0):
        return []
    parts = [part.strip() for cell in built.cells for part in flat(cell.blocks).splitlines() if part.strip()]
    return [Line(text, raw.bbox[0], raw.bbox[2], top, bottom, 0.0, False, in_margin=True) for text in parts]


def _box_of(char: dict[str, Any], boxes: list[Box]) -> Box | None:
    x, y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2
    return next((box for box in boxes if box[0] <= x < box[2] and box[1] <= y < box[3]), None)


def _finished(item: Line | PageTable) -> list[Line | Block]:
    return [item] if isinstance(item, Line) else table(item.cells)
