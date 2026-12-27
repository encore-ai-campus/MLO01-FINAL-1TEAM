"""텍스트 PDF → 문단과 표. 도구가 준 글자밖에 없어 빠짐을 알 수 없으므로, 의심되는 쪽은 `pdf_checks.py` 가 알림."""
import io
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pdfplumber
from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect
from pdfplumber.page import Page

from rag_pipeline.convert.blocks import Block
from rag_pipeline.convert.errors import ConvertError, Notices
from rag_pipeline.convert.pdf_checks import Look, check_page, check_text
from rag_pipeline.convert.pdf_lines import Line, join_lines, without_margins
from rag_pipeline.convert.pdf_tables import Box, PageTable, find_tables, join_tables, page_table
from rag_pipeline.convert.pdf_text import cell_text, lines_of, readable
from rag_pipeline.convert.tables import table


@dataclass
class _Page:
    lines: list[Line]
    tables: list[PageTable]
    look: Look


def read_pdf(data: bytes, max_pages: int, notices: Notices) -> list[Block]:
    try:
        with pdfplumber.open(io.BytesIO(data), pages=range(1, max_pages + 2)) as pdf:
            pages = list(_pages(pdf, max_pages, notices))
    except (ConvertError, RecursionError):
        raise
    except Exception as e:  # noqa: BLE001  깨진 PDF 에서 도구가 내는 예외는 정해져 있지 않음
        causes = list(_causes(e))
        if any(isinstance(cause, MemoryError) for cause in causes):  # 도구가 감싸 내므로 풀어서 봄
            raise MemoryError from None
        raise ConvertError("ENCRYPTED" if any(isinstance(cause, (PDFPasswordIncorrect, PDFEncryptionError)) for cause in causes) else "BROKEN") from None
    kept, removed = without_margins([page.lines for page in pages])
    notices.add("MARGIN_LINE", len(removed))
    notices.left_out += [line.text for line in removed]
    notices.is_unread |= any(page.look.unread for page in pages)
    if not any(lines or page.tables for lines, page in zip(kept, pages) if not page.look.unread):  # 도장이나 문서 번호뿐인 스캔본도
        raise ConvertError("SCANNED" if any(page.look.unread or page.look.pictured for page in pages) else "EMPTY")
    joined = join_tables([_in_order(lines, page.tables) for lines, page in zip(kept, pages)])
    return list(join_lines([[block for item in page for block in _finished(item)] for page in joined]))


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
    return _Page(lines, [page_table(one, lambda box: cell_text(inside.get(box, []))) for one in found], look)


def _box_of(char: dict[str, Any], boxes: list[Box]) -> Box | None:
    x, y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2
    return next((box for box in boxes if box[0] <= x < box[2] and box[1] <= y < box[3]), None)


def _in_order(lines: list[Line], tables: list[PageTable]) -> list[Line | PageTable]:
    return sorted([*lines, *tables], key=lambda item: item.top)


def _finished(item: Line | PageTable) -> list[Line | Block]:
    return [item] if isinstance(item, Line) else table(item.cells)
