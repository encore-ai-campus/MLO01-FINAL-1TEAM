"""PDF 의 줄 → 문단: 쪽마다 되풀이되는 머리글 · 쪽 번호를 빼고, 줄바꿈으로 잘린 문장을 이음."""
import re
from collections.abc import Iterator
from dataclasses import dataclass

from rag_pipeline.convert.blocks import Block
from rag_pipeline.convert.headings import looks_like_heading
from rag_pipeline.convert.toc import LEADER

NEAR_PAGES, REPEATED_PAGES = 4, 3  # 앞뒤 네 쪽 안에서 (자기를 넣어) 세 쪽 이상
SAME_HEIGHT = 3.0  # 쪽마다 조금 흔들리는 폭
FULL_LINE = 2.0  # 오른쪽 끝까지 남은 자리가 글자 크기의 이만큼 안이면 꽉 찬 줄
LONG_LINE = 0.6  # 양쪽을 맞추지 않은 글: 문장이 끝나지 않았고 폭의 이만큼을 넘으면 이어진 줄
PARAGRAPH_GAP = 1.0  # 줄 사이가 글자 크기의 이만큼 넘게 비면 다른 문단
KNOWN_BREAK_SHARE = 0.05  # 줄 끝에 빈칸 글자가 있는 줄이 이만큼이면 그 표시를 믿음
_PAGE_NUMBER = re.compile(r"([-–—])\s*\d{1,4}\s*\1|\d{1,4}\s*/\s*\d{1,4}|\d{1,4}\s*쪽")  # 숫자만 있는 줄은 본문의 값일 수 있어 되풀이될 때만 뺌
_ITEM = re.compile(r"\(?\d{1,3}[.)](?!\d)|\(?[가-하][.)]|[①-⑳㉠-㉻ⅰ-ⅻⅠ-Ⅻ]|[-–•·ㆍ※○●◦□■◆◇▶▷*◎☞]|[\[<【]?\s*별\s*[표지]|부\s*칙(?:\s|$|<)|[<\[【]")
_OVER_HYPHEN = re.compile(r"\d-\n\d|\d\n-\d")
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


def without_margins(pages: list[list[Line]]) -> tuple[list[list[Line]], int]:
    """(머리글 · 바닥글 · 쪽 번호를 뺀 쪽들, 뺀 줄 수). 규정집은 규정마다 머리글이 달라 가까운 쪽끼리 견줌."""
    margins = [[(_shape(line), line.top) for line in lines if line.in_margin] for lines in pages]
    kept = []
    for number, lines in enumerate(pages):
        near = margins[max(0, number - NEAR_PAGES):number + NEAR_PAGES + 1]
        kept.append([line for line in lines if not (line.in_margin and _is_running_head(line, near))])
    return kept, sum(map(len, pages)) - sum(map(len, kept))


def _is_running_head(line: Line, near: list[list[tuple[str, float]]]) -> bool:
    return bool(_PAGE_NUMBER.fullmatch(line.text)) or _repeats(line, near)


def _repeats(line: Line, near: list[list[tuple[str, float]]]) -> bool:
    """같은 줄이 가까운 쪽들의 같은 높이에 있는지."""
    shape = _shape(line)
    return sum(any(shape == other and abs(line.top - top) <= SAME_HEIGHT for other, top in margin) for margin in near) >= REPEATED_PAGES


def _shape(line: Line) -> str:
    """쪽마다 바뀌는 숫자를 지운 모양. 조문은 숫자가 다르면 다른 줄이라 그대로 둠."""
    text = "".join(line.text.split())
    return text if looks_like_heading(line.text) else re.sub(r"\d+", "0", text)


def join_lines(pages: list[list[Line | Block]]) -> Iterator[Block]:
    lines = [item for page in pages for item in page if isinstance(item, Line)]
    known = sum(line.space_after for line in lines) >= len(lines) * KNOWN_BREAK_SHARE
    text, last = "", None
    for item, sides in _with_sides(pages):
        glue = _glue(*last, item, known) if last and isinstance(item, Line) else None
        if glue is not None:
            text, last = text + glue + item.text, (item, sides)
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
    if _BOTH_DIGITS.search(border) or _starts_item(following.text):
        return None
    if not _runs_on(line, sides, following):
        return None
    return " " if line.space_after or not known else ""


def _starts_item(text: str) -> bool:
    return bool(_ITEM.match(text)) or looks_like_heading(text)


def _runs_on(line: Line, sides: tuple[float, float], following: Line) -> bool:
    if following.top - line.bottom > line.size * PARAGRAPH_GAP or LEADER.search(line.text):
        return False
    left, right = sides
    if right - line.x1 <= line.size * FULL_LINE:
        return True
    return line.x1 - left > (right - left) * LONG_LINE and not line.text.endswith((".", "다", ">", "]", ":"))
