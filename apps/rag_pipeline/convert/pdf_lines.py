"""PDF 의 줄 → 문단: 쪽마다 되풀이되는 머리글 · 쪽 번호를 빼고, 줄바꿈으로 잘린 문장을 이음."""
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace

from rag_pipeline.convert.attached import find_attached, names_only
from rag_pipeline.convert.blocks import Block
from rag_pipeline.convert.headings import ATTACHED, find_heading, looks_like_heading
from rag_pipeline.convert.toc import LEADER

NEAR_PAGES, REPEATED_PAGES = 4, 3  # 앞뒤 네 쪽 안에서 (자기를 넣어) 세 쪽 이상
SAME_HEIGHT = 3.0  # 쪽마다 조금 흔들리는 폭
FULL_LINE = 2.0  # 오른쪽 끝까지 남은 자리가 글자 크기의 이만큼 안이면 꽉 찬 줄
LONG_LINE = 0.6  # 양쪽을 맞추지 않은 글: 문장이 끝나지 않았고 폭의 이만큼을 넘으면 이어진 줄
SAME_SIZE = 0.5  # 한 문장이 줄을 바꾸면 글자 크기는 같음
PARAGRAPH_GAP = 1.0  # 줄 사이가 글자 크기의 이만큼 넘게 비면 다른 문단
KNOWN_BREAK_SHARE = 0.05  # 줄 끝에 빈칸 글자가 있는 줄이 이만큼이면 그 표시를 믿음
_PAGE_NUMBER = re.compile(r"([-–—])\s*\d{1,4}\s*\1|\d{1,4}\s*/\s*\d{1,4}|\d{1,4}\s*쪽")  # 숫자만 있는 줄은 본문의 값일 수 있어 되풀이될 때만 뺌
_ITEM = re.compile(r"\(?\d{1,3}[.)](?!\d)|\(?[가-하][.)]|\d{1,2}-\d{1,2}\s|[IVX]{1,5}\.\s|ㅇ\s|[①-⑳➀-➓㉠-㉻ⅰ-ⅻⅠ-Ⅻ]|[-–•‣▪·ㆍ※○●◦□■◆◇▶▷❍➤⇒*◎☞]|[<\[【]")
_OVER_HYPHEN = re.compile(r"\d-\n\d|\d\n-\d")
_NUMBERED_FORM = re.compile(r"[\[<【〔〈(]?\s*(?:붙\s*임|별\s*첨|서\s*식|양\s*식|첨\s*부|부\s*록|참\s*고)\s*(?:제\s*)?\d")
_ENDED = re.compile(r"(?:다|[.。:>\])】〕])$")  # 문장이나 줄이 끝난 꼴
_BOTH_DIGITS = re.compile(r"\d\n\d")  # `100분의 5` 와 `16. 장비`: 이으면 값이 바뀜


@dataclass(frozen=True)
class Line:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float
    size: float
    space_after: bool  # 줄 끝에 빈칸 글자가 있음: 낱말 사이에서 줄이 바뀜
    in_margin: bool = False  # 머리글 · 바닥글이 놓이는 높이
    bullet: bool = False  # 줄 맨 앞의 알 수 없는 글자를 `-` 로 바꿈
    main_size: float = 0.0  # 그 줄에서 가장 많은 글자의 크기. 괄호나 영문 몇 자만 다른 줄이 있음
    goes_on: bool = False  # 앞줄에서 이어진 줄: 제목처럼 보여도 문장의 가운데


def without_margins(pages: list[list[Line]]) -> tuple[list[list[Line]], int]:
    """(머리글 · 바닥글 · 쪽 번호를 뺀 쪽들, 뺀 줄 수). 규정집은 규정마다 머리글이 달라 가까운 쪽끼리 견줌."""
    margins = [[(_shapes(line, number), line.top) for line in lines if line.in_margin] for number, lines in enumerate(pages)]
    kept = []
    for number, lines in enumerate(pages):
        near = margins[max(0, number - NEAR_PAGES):number + NEAR_PAGES + 1]
        kept.append([line for line in lines if not (line.in_margin and _is_running_head(line, number, near))])
    return kept, sum(map(len, pages)) - sum(map(len, kept))


def _is_running_head(line: Line, number: int, near: list[list[tuple[set[str], float]]]) -> bool:
    """가까운 쪽들의 같은 높이에 같은 줄이 있거나 쪽 번호. 별지 · 붙임 제목은 쪽마다 하나씩 이어져도 머리글이 아님."""
    if _PAGE_NUMBER.fullmatch(line.text):
        return True
    if find_attached(line.text) or _NUMBERED_FORM.match(line.text):
        return False
    return any(_pages_with(shape, line.top, near) >= REPEATED_PAGES for shape in _shapes(line, number))


def _pages_with(shape: str, top: float, near: list[list[tuple[set[str], float]]]) -> int:
    return sum(any(shape in shapes and abs(top - other) <= SAME_HEIGHT for shapes, other in margin) for margin in near)


def _shapes(line: Line, number: int) -> set[str]:
    """견줄 꼴: 글자 그대로와, 숫자 하나가 쪽과 함께 느는 것(쪽 번호). 다른 숫자가 다르면 다른 줄이라 금액 · 호봉은 남음."""
    text = "".join(line.text.split())
    numbers = [] if looks_like_heading(line.text) else re.finditer(r"\d{1,4}", text)
    return {text, *(f"{text[:found.start()]}#{int(found[0]) - number}#{text[found.end():]}" for found in numbers)}


def join_lines(pages: list[list[Line | Block]]) -> Iterator[Block]:
    lines = [item for page in pages for item in page if isinstance(item, Line)]
    known = sum(line.space_after for line in lines) >= len(lines) * KNOWN_BREAK_SHARE
    text, last = "", None
    for item, sides in _with_sides(pages):
        glue = _glue(*last, item, known) if last and isinstance(item, Line) else None
        if glue is not None:
            text, last = text + glue + item.text, (replace(item, goes_on=True), sides)
            continue
        if text:
            yield Block(text)
        text, last = (item.text, (item, sides)) if isinstance(item, Line) else ("", None)
        if isinstance(item, Block):
            yield item
    if text:
        yield Block(text)


def _with_sides(pages: list[list[Line | Block]]) -> Iterator[tuple[Line | Block, tuple[float, float]]]:
    """줄마다 그 쪽 글의 왼쪽 끝과 오른쪽 끝을 붙임."""
    for page in pages:
        lines = [item for item in page if isinstance(item, Line)]
        sides = (min((line.x0 for line in lines), default=0.0), max((line.x1 for line in lines), default=0.0))
        yield from ((item, sides) for item in page)


def _glue(line: Line, sides: tuple[float, float], following: Line, known: bool) -> str | None:
    """두 줄 사이에 넣을 글자. 이어진 문장이 아니면 None."""
    border = f"{line.text[-2:]}\n{following.text[:2]}"
    if _OVER_HYPHEN.search(border):
        return ""
    if _BOTH_DIGITS.search(border) or _is_whole_title(line):
        return None
    if _starts_item(following.text) and not _cites_attached(line, following):
        return None
    if not _runs_on(line, sides, following):
        return None
    return " " if line.space_after or not known else ""


def _starts_item(text: str) -> bool:
    return any((_ITEM.match(text), looks_like_heading(text), find_heading(text)))


def _cites_attached(line: Line, following: Line) -> bool:
    """`… 정산하는 절차는` / `[별표 1] 기준에 의하여 …`: 끝나지 않은 문장 뒤의 별표는 제목이 아님. 제목으로 보면 그 줄이 조각의 본문에서 빠짐.
    마침표 없는 각주 다음의 제목은 글자 크기가 다름."""
    if names_only(following.text) or _ENDED.search(line.text):
        return False
    if abs(line.main_size - following.main_size) >= SAME_SIZE:
        return False
    found = find_heading(following.text)
    return found is not None and found.level == ATTACHED


def _is_whole_title(line: Line) -> bool:
    """장 · 부칙 · 별표 이름만 있는 줄. 가운데 정렬한 제목은 다음 줄이 이어진 것처럼 보임."""
    found = None if line.goes_on else find_heading(line.text)
    return bool(found and not found.rest) and found.level is not None


def _runs_on(line: Line, sides: tuple[float, float], following: Line) -> bool:
    if following.top - line.bottom > line.size * PARAGRAPH_GAP or LEADER.search(line.text):
        return False
    left, right = sides
    if right - line.x1 <= line.size * FULL_LINE:
        return True
    return line.x1 - line.x0 > (right - left) * LONG_LINE and not line.text.endswith((".", "다", ">", "]", ":"))


def join_cell(lines: list[str]) -> str:
    """칸 안에서 바뀐 줄을 이음. 하이픈이 걸친 번호는 붙이고, 항목이 시작하면 줄을 남김."""
    text = ""
    for line in lines:
        over_hyphen = _OVER_HYPHEN.search(f"{text[-2:]}\n{line[:2]}")
        text += ("" if over_hyphen or not text else "\n" if _starts_item(line) else " ") + line
    return text
