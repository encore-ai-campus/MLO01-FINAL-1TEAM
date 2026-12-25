"""PDF 에서 의심되는 쪽을 번호와 함께 알림. 견줄 원본이 없어 빠짐을 약속할 수 없는 대신 검수자가 볼 자리를 가리킴."""
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from pdfminer.pdftypes import resolve1
from pdfminer.utils import decode_text
from pdfplumber.page import Page

from rag_pipeline.convert.errors import ConvertError, Notices
from rag_pipeline.convert.pdf_lines import Line
from rag_pipeline.convert.pdf_text import UNKNOWN, UNREADABLE, is_blank

# 1단계에서 실물 PDF 로 정한 값
MIN_PAGE_CHARS = 20  # 이보다 적은데 그림이 있으면 읽지 못한 쪽
UNREADABLE_RATIO = 0.05  # 한 쪽에서 알 수 없는 글자가 이만큼 넘고
UNREADABLE_KINDS = 10  # 그 종류가 이만큼이면 실패. 전결표처럼 같은 기호 하나를 되풀이한 쪽은 글이 깨진 것이 아님
BIG_IMAGE, FULL_IMAGE = 0.1, 0.8  # 쪽 넓이에서 그림이 차지하는 몫
COLUMN_LINES = 8  # 가운데가 비고 양쪽에 글이 있는 줄이 이만큼이면 두 단
COLUMN_LETTERS = 4  # 한쪽에 이만큼은 있어야 글. `부        칙` 은 두 단이 아님
_VALUES = {"Widget": "V", "FreeText": "Contents"}  # 양식 칸의 값, 메모 상자의 글


@dataclass(frozen=True)
class Look:
    unread: bool  # 그림이나 선뿐이라 글자를 읽지 못한 쪽
    pictured: bool  # 큰 그림이 있는 쪽


def check_page(page: Page, notices: Notices) -> Look:
    number, chars = page.page_number, [char for char in page.chars if not is_blank(char)]
    _refuse_unreadable([char["text"] for char in chars])
    area = float(page.width * page.height) or 1.0
    shares = [abs((image["x1"] - image["x0"]) * (image["bottom"] - image["top"])) / area for image in page.images]
    biggest = max(shares, default=0)
    unread = len(chars) < MIN_PAGE_CHARS and (biggest >= BIG_IMAGE if chars else bool(shares or page.curves))  # 글자를 그림이나 선으로 그린 쪽
    notices.add("UNREAD_PAGE", unread, number)
    notices.add("OCR_LAYER", not unread and biggest >= FULL_IMAGE, number)
    notices.add("IMAGE", 0 if unread else sum(BIG_IMAGE <= share < FULL_IMAGE for share in shares), number)
    notices.add("ROTATED", sum(not char["upright"] for char in chars), number)
    notices.add("FILLED_FIELD", sum(_written(page)), number)
    return Look(unread, biggest >= BIG_IMAGE)


def check_text(page: Page, chars: list[dict[str, Any]], lines: list[Line], tables: list[tuple[float, float]], notices: Notices) -> None:
    """`tables` 는 표마다의 위와 아래."""
    number = page.page_number
    bullets = sum(line.bullet for line in lines)
    beside = sum(top <= (line.top + line.bottom) / 2 <= bottom for top, bottom in tables for line in lines)
    notices.add("BULLET", bullets, number)
    notices.add("UNREADABLE", sum(char["text"] == UNKNOWN for char in chars) - bullets, number)
    notices.add("TEXT_BESIDE_TABLE", beside, number)  # 선 밖의 글은 표의 줄과 떨어져 뒤섞일 수 있음
    notices.add("TWO_COLUMNS", _two_columns(float(page.width), [char for char in chars if char["text"].strip()], lines), number)


def _refuse_unreadable(texts: list[str]) -> None:
    kinds = Counter(text for text in texts if UNREADABLE.fullmatch(text))
    if len(kinds) >= UNREADABLE_KINDS and kinds.total() / len(texts) > UNREADABLE_RATIO:
        raise ConvertError("UNREADABLE_FONT")


def _written(page: Page) -> Iterator[bool]:
    """값이 든 양식 칸과 글을 쓴 메모 상자마다 참. 깨진 메모 하나 때문에 문서를 버리지 않게 하나씩 엶."""
    for note in resolve1(page.page_obj.annots) or []:
        try:
            data = resolve1(note)
            value = resolve1(data.get(_VALUES.get(getattr(resolve1(data.get("Subtype")), "name", None), "")))
            yield bool((decode_text(value) if isinstance(value, bytes) else value).strip()) if isinstance(value, (bytes, str)) else False
        except (ValueError, AttributeError, TypeError):  # 부호가 깨진 글도 쓴 글
            yield True


def _two_columns(width: float, letters: list[dict[str, Any]], lines: list[Line]) -> bool:
    """가운데 띠를 지나는 글자가 없고 양쪽에 글이 있는 줄이 많은 쪽."""
    left, right = width * 0.47, width * 0.53
    wide = [line for line in lines if line.x0 < left and line.x1 > right]
    return len(wide) >= COLUMN_LINES and sum(_is_split(letters, line, left, right) for line in wide) >= COLUMN_LINES


def _is_split(letters: list[dict[str, Any]], line: Line, left: float, right: float) -> bool:
    own = [char for char in letters if line.top <= (char["top"] + char["bottom"]) / 2 <= line.bottom]
    before, after = sum(char["x1"] <= left for char in own), sum(char["x0"] >= right for char in own)
    return min(before, after) >= COLUMN_LETTERS and before + after == len(own)
