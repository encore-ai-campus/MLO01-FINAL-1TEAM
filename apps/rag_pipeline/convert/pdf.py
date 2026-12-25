"""텍스트 PDF → 문단과 표. 도구가 준 글자밖에 없어 빠짐을 알 수 없으므로, 의심되는 쪽을 번호와 함께 알림."""
import io
import re
import statistics
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pdfplumber
from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect
from pdfminer.pdftypes import resolve1
from pdfminer.utils import decode_text
from pdfplumber.page import Page
from pdfplumber.utils.exceptions import PdfminerException

from rag_pipeline.convert.blocks import Block, plain
from rag_pipeline.convert.errors import ConvertError, Notices
from rag_pipeline.convert.pdf_lines import Line, join_lines, without_margins
from rag_pipeline.convert.pdf_tables import cells_of, find_tables
from rag_pipeline.convert.tables import table

# 1단계에서 실물 PDF 로 정한 값(보고서 F/report_1.md). 회사 정책이 아니라 읽기의 정확도를 정하는 값
MIN_PAGE_CHARS = 20  # 이보다 적은데 그림이 있으면 읽지 못한 쪽
UNREADABLE_RATIO = 0.05  # 한 쪽에서 알 수 없는 글자가 이만큼 넘고
UNREADABLE_KINDS = 10  # 그 종류가 이만큼이면 실패. 전결표처럼 같은 기호 하나를 되풀이한 쪽은 글이 깨진 것이 아님
UNKNOWN = "\ufffd"  # 알 수 없는 글자 자리에 남기는 표시
WORD_GAP, WORD_GAP_WITH_SPACES = 0.2, 0.5  # 글자 크기의 이만큼 벌어지면 빈칸. 빈칸 글자가 따로 있는 쪽은 넉넉히(첫 글자 뒤가 조금 벌어진 문서가 있음)
SPACE_SHARE = 0.05
SPACE_WIDTH = 0.4  # 글자 크기에서 빈칸의 폭이 넘지 않는 몫. 한글은 0.9 안팎
BIG_IMAGE, FULL_IMAGE = 0.1, 0.8  # 쪽 넓이에서 그림이 차지하는 몫
MARGIN_SHARE = 0.12  # 쪽의 위 · 아래에서 머리글이 놓이는 몫
COLUMN_LINES = 8  # 가운데가 비고 양쪽에 글이 있는 줄이 이만큼이면 두 단
_UNREADABLE = re.compile(r"\(cid:\d+\)|[\ue000-\uf8ff\ufffd\U000f0000-\U0010fffd\x00-\x08\x0e-\x1f]")
_BULLET = re.compile(rf"\s*{UNKNOWN}\s*(?=[^\s{UNKNOWN}])")  # 줄 맨 앞의 하나
_AROUND = [(right, down) for right in (-1, 0, 1) for down in (-1, 0, 1)]


@dataclass
class _Page:
    number: int
    lines: list[Line]
    tables: list[tuple[float, Block]]
    read: bool
    blank: bool


def read_pdf(data: bytes, max_pages: int, notices: Notices) -> list[Block]:
    try:
        with pdfplumber.open(io.BytesIO(data), pages=range(1, max_pages + 2)) as pdf:
            pages = list(_pages(pdf, max_pages, notices))
    except (ConvertError, MemoryError, RecursionError):
        raise
    except Exception as e:  # noqa: BLE001  깨진 PDF 에서 도구가 내는 예외는 정해져 있지 않음
        cause = e.args[0] if isinstance(e, PdfminerException) and e.args else e
        raise ConvertError("ENCRYPTED" if isinstance(cause, (PDFPasswordIncorrect, PDFEncryptionError)) else "BROKEN") from None
    if not any(page.read and not page.blank for page in pages):
        raise ConvertError("SCANNED" if any(not page.read for page in pages) else "EMPTY")
    for page in pages:
        notices.add("UNREAD_PAGE", not page.read, page.number)
    kept, removed = without_margins([page.lines for page in pages])
    notices.add("MARGIN_LINE", removed)
    return list(join_lines([_in_order(lines, page.tables) for lines, page in zip(kept, pages)]))


def _pages(pdf: pdfplumber.PDF, max_pages: int, notices: Notices) -> Iterator[_Page]:
    if len(pdf.pages) > max_pages:
        raise ConvertError("TOO_MANY_PAGES")
    for page in pdf.pages:
        yield _read_page(page, notices)
        page.close()  # 읽은 쪽의 글자와 선을 놓아 줌. 두면 쪽수만큼 메모리가 늚


def _in_order(lines: list[Line], tables: list[tuple[float, Block]]) -> list[Line | Block]:
    return [item for _, item in sorted([(line.top, line) for line in lines] + tables, key=lambda pair: pair[0])]


def _read_page(page: Page, notices: Notices) -> _Page:
    number = page.page_number
    area = float(page.width * page.height) or 1.0
    shares = [abs((image["x1"] - image["x0"]) * (image["bottom"] - image["top"])) / area for image in page.images]
    letters = sum(bool(char["text"].strip()) for char in page.chars)
    unread = max(shares, default=0) >= BIG_IMAGE if letters else bool(shares or page.curves)  # 글자를 그림이나 선으로 그린 쪽
    unread = unread and letters < MIN_PAGE_CHARS
    notices.add("OCR_LAYER", not unread and max(shares, default=0) >= FULL_IMAGE, number)
    notices.add("IMAGE", not unread and sum(BIG_IMAGE <= share < FULL_IMAGE for share in shares), number)
    notices.add("FILLED_FIELD", sum(map(_has_value, page.annots)), number)
    _mark_unreadable(page.chars)
    if _overprinted(page.chars):
        page = page.dedupe_chars()
    gap = WORD_GAP_WITH_SPACES if sum(char["text"] == " " for char in page.chars) > len(page.chars) * SPACE_SHARE else WORD_GAP
    found = find_tables(page)
    boxes = [cell for one in found for cell in one.cells]
    outside = page.filter(lambda obj: obj["object_type"] != "char" or not _inside(obj, boxes))
    lines = list(_lines(outside, gap, notices, number))
    beside = sum(one.bbox[1] <= (line.top + line.bottom) / 2 <= one.bbox[3] for one in found for line in lines)
    notices.add("TEXT_BESIDE_TABLE", beside, number)  # 선 밖의 글은 표의 줄과 떨어져 뒤섞일 수 있음
    notices.add("TWO_COLUMNS", _two_columns(page, lines), number)
    tables = [(one.bbox[1], block) for one in found for block in table(cells_of(one, gap))]
    left = [line.text for line in lines] + [cell for _, block in tables for row in block.rows or () for cell in row]
    notices.add("UNREADABLE", sum(text.count(UNKNOWN) for text in left), number)
    return _Page(number, lines, tables, read=not unread, blank=not letters and not unread)


def _overprinted(chars: list[dict[str, Any]]) -> bool:
    """굵게 보이려고 같은 글자를 거의 같은 자리(1pt 안)에 겹쳐 찍은 쪽. 겹친 글자를 빼는 일이 오래 걸려 있을 때만 하려고 먼저 봄."""
    seen: set[tuple[str, int, int]] = set()
    for char in chars:
        letter, x, y = char["text"], int(char["x0"]), int(char["top"])
        if any((letter, x + right, y + down) in seen for right, down in _AROUND):
            return True
        seen.add((letter, x, y))
    return False


def _inside(char: dict[str, Any], boxes: list[tuple[float, float, float, float]]) -> bool:
    x, y = (char["x0"] + char["x1"]) / 2, (char["top"] + char["bottom"]) / 2
    return any(x0 <= x < x1 and top <= y < bottom for x0, top, x1, bottom in boxes)


def _lines(page: Any, gap: float, notices: Notices, number: int) -> Iterator[Line]:
    spaces = [(char["top"], char["x0"]) for char in page.chars if char["text"].isspace()]
    for found in page.extract_text_lines(x_tolerance_ratio=gap, strip=False):
        text = plain(found["text"])
        if not text.strip():
            continue
        if _BULLET.match(text):
            notices.add("BULLET", 1, number)
            text = _BULLET.sub("- ", text, count=1)
        size = statistics.median(char["size"] for char in found["chars"])
        ends_with_space = text[-1:].isspace() or any(abs(top - found["top"]) < size / 2 and x0 >= found["x1"] - 1 for top, x0 in spaces)
        yield Line(text.strip(), found["x0"], found["x1"], found["top"], found["bottom"], size, ends_with_space,
                   found["bottom"] < page.height * MARGIN_SHARE or found["top"] > page.height * (1 - MARGIN_SHARE))


def _mark_unreadable(chars: list[dict[str, Any]]) -> None:
    """알 수 없는 글자를 `UNKNOWN` 으로 바꿈. 글꼴이 통째로 깨진 쪽이면 실패."""
    kinds = Counter()
    for char in chars:
        if char["text"] == "\x00" and char["width"] <= char["size"] * SPACE_WIDTH:  # 빈칸 글자를 0 으로 적는 프로그램이 있음
            char["text"] = " "
        elif _UNREADABLE.fullmatch(char["text"]):
            kinds[char["text"]] += 1
            char["text"] = UNKNOWN
    if len(kinds) >= UNREADABLE_KINDS and kinds.total() / len(chars) > UNREADABLE_RATIO:
        raise ConvertError("UNREADABLE_FONT")


def _has_value(annotation: dict[str, Any]) -> bool:
    """값이 든 양식 칸, 글을 쓴 메모 상자. 글자로 뽑히지 않음."""
    data = annotation.get("data") or {}
    kind = getattr(resolve1(data.get("Subtype")), "name", None)
    written = resolve1(data.get({"Widget": "V", "FreeText": "Contents"}.get(kind, "")))
    return bool((decode_text(written) if isinstance(written, bytes) else written).strip()) if isinstance(written, (bytes, str)) else False


def _two_columns(page: Any, lines: list[Line]) -> bool:
    """가운데 띠를 지나는 글자가 없고 양쪽에 글이 있는 줄이 많은 쪽."""
    left, right = page.width * 0.47, page.width * 0.53
    letters = [char for char in page.chars if char["text"].strip()]
    middle = [(char["top"] + char["bottom"]) / 2 for char in letters if char["x0"] < right and char["x1"] > left]
    wide = [line for line in lines if line.x0 < left and line.x1 > right]
    return sum(not any(line.top <= height <= line.bottom for height in middle) for line in wide) >= COLUMN_LINES
