"""PDF 의 줄 → 문단: 쪽마다 되풀이되는 머리글 · 쪽 번호를 빼고, 줄바꿈으로 잘린 문장을 이음."""
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Literal

from rag_pipeline.convert.attached import find_attached, names_only
from rag_pipeline.convert.blocks import Block
from rag_pipeline.convert.headings import find_heading, looks_like_heading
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
_TITLE_NUMBER = re.compile(r"(?:(별[표지])\D*?|제)(\d+)(-\d+)?(?:호|([조편장절관]))?(의\d+)?")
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
    in_turn: bool = False  # 앞 제목의 다음 번호로 시작하는 줄: 마침표 없는 항목 뒤에 와도 제목
    goes_on: bool = False  # 앞줄에서 이어진 줄: 제목처럼 보여도 문장의 가운데
    read: Literal["", "line", "row", "paragraph"] = ""  # 그림에서 읽은 글의 꼴(`rag_shared.text_reading.Text`). `line` 만 이웃과 이음


def repeated_in_margins(pages: list[list[Line]], lines: Iterable[tuple[int, Line]]) -> bool:
    """(쪽, 머리글 높이의 줄) 가운데 하나라도 다른 쪽의 같은 높이에도 있는지."""
    margins = _margins(pages)
    return any(_pages_with(shape, line.top, margins) > 1 for number, line in lines for shape in _shapes(line, number))


def _margins(pages: list[list[Line]]) -> list[list[tuple[set[str], float]]]:
    return [[(_shapes(line, number), line.top) for line in lines if line.in_margin] for number, lines in enumerate(pages)]


def without_margins(pages: list[list[Line]]) -> tuple[list[list[Line]], list[Line]]:
    """(머리글 · 바닥글 · 쪽 번호를 뺀 쪽들, 뺀 줄). 규정집은 규정마다 머리글이 달라 가까운 쪽끼리 견줌."""
    margins = _margins(pages)
    kept, removed = [], []
    for number, lines in enumerate(pages):
        before = margins[max(0, number - NEAR_PAGES):number]
        near = [*before, *margins[number:number + NEAR_PAGES + 1]]
        heads = [_is_running_head(line, number, near) and not _is_first_title(line, before) for line in lines]
        kept.append([line for line, is_head in zip(lines, heads) if not is_head])
        removed += [line for line, is_head in zip(lines, heads) if is_head]
    return kept, removed


def _is_running_head(line: Line, number: int, near: list[list[tuple[set[str], float]]]) -> bool:
    """가까운 쪽들의 같은 높이에 같은 줄이 있거나 쪽 번호. 별표 · 별지 제목은 쪽마다 하나씩 이어져도 머리글이 아님."""
    if not line.in_margin:
        return False
    if _PAGE_NUMBER.fullmatch(line.text):
        return True
    if find_attached(line.text):
        return False
    return any(_pages_with(shape, line.top, near) >= REPEATED_PAGES for shape in _shapes(line, number))


def _is_first_title(line: Line, before: list[list[tuple[set[str], float]]]) -> bool:
    """여러 쪽에 걸친 붙임 · 서식의 첫 쪽. 제목이 쪽마다 되풀이되어도 한 번은 남겨야 그 글이 앞 조문에 붙지 않음."""
    return bool(_NUMBERED_FORM.match(line.text)) and not _pages_with("".join(line.text.split()), line.top, before)


def _pages_with(shape: str, top: float, near: list[list[tuple[set[str], float]]]) -> int:
    return sum(any(shape in shapes and abs(top - other) <= SAME_HEIGHT for shapes, other in margin) for margin in near)


def _shapes(line: Line, number: int) -> set[str]:
    """견줄 꼴: 글자 그대로와, 숫자 하나가 쪽과 함께 느는 것(쪽 번호). 다른 숫자가 다르면 다른 줄이라 금액 · 호봉은 남음.
    붙임 · 서식의 번호는 쪽과 함께 늘어도 제목이라, 번호까지 같은 줄만 견줌."""
    text = "".join(line.text.split())
    numbers = [] if looks_like_heading(line.text) or _NUMBERED_FORM.match(line.text) else re.finditer(r"\d{1,4}", text)
    return {text, *(f"{text[:found.start()]}#{int(found[0]) - number}#{text[found.end():]}" for found in numbers)}


def join_lines(pages: list[list[Line | Block]]) -> Iterator[Block]:
    lines = [item for page in pages for item in page if isinstance(item, Line)]
    lines = [line for line in lines if not line.read]  # 그림에서 읽은 줄의 끝에는 빈칸이 남지 않음
    known = sum(line.space_after for line in lines) >= len(lines) * KNOWN_BREAK_SHARE
    text, last, titles = "", None, _Titles()
    for item, sides in _with_sides(pages):
        if isinstance(item, Line):
            item = replace(item, in_turn=titles.expects(item.text))
        glue = _glue(*last, item, known) if last and isinstance(item, Line) else None
        if glue is not None:
            text, last = text + glue + item.text, (replace(item, goes_on=True), sides)
            continue
        if text:
            yield Block(text)
        text, last = (item.text, (item, sides)) if isinstance(item, Line) else ("", None)
        titles.pass_by(text)
        if isinstance(item, Block):
            yield item
    if text:
        yield Block(text)


class _Titles:
    """지나온 제목의 번호(조 · 장 · 별표마다). 진짜 제목은 차례로 오고, 문장 속의 언급은 대개 앞이나 먼 뒤를 가리킴."""

    def __init__(self) -> None:
        self._last: dict[str, int] = {}

    def expects(self, line: str) -> bool:
        kind, number, branch = _numbered(line)
        before = self._last.get(kind)
        if before is None or number == 1:
            return number == 1 and not kind.startswith("별")  # 규정마다 제1조로 돌아가고, 별표는 제목보다 언급이 먼저 나옴
        return number == before + 1 or (before if branch else None) == number

    def pass_by(self, line: str) -> None:
        kind, number, _ = _numbered(line)
        if kind:
            self._last[kind] = number


def _numbered(line: str) -> tuple[str, int, bool]:
    """제목으로 읽히는 줄의 (종류, 번호, 가지 번호인지). 아니면 종류가 빔."""
    title = find_heading(line)
    found = _TITLE_NUMBER.match("".join(title.title.split())) if title else None
    if not found:
        return "", 0, False
    return (found[1] or "") + (found[4] or ""), int(found[2]), bool(found[3] or found[5])


def _with_sides(pages: list[list[Line | Block]]) -> Iterator[tuple[Line | Block, tuple[float, float]]]:
    """줄마다 그 쪽 글의 왼쪽 끝과 오른쪽 끝을 붙임."""
    for page in pages:
        lines = [item for item in page if isinstance(item, Line)]
        sides = (min((line.x0 for line in lines), default=0.0), max((line.x1 for line in lines), default=0.0))
        yield from ((item, sides) for item in page)


def _glue(line: Line, sides: tuple[float, float], following: Line, known: bool) -> str | None:
    """두 줄 사이에 넣을 글자. 이어진 문장이 아니면 None."""
    if not {line.read, following.read} <= {"", "line"}:
        return None
    border = f"{line.text[-2:]}\n{following.text[:2]}"
    if _OVER_HYPHEN.search(border):
        return ""
    if _BOTH_DIGITS.search(border) or _is_whole_title(line):
        return None
    if _starts_item(following.text) and not _cites(line, following):
        return None
    if not _runs_on(line, sides, following):
        return None
    return " " if any((line.space_after, line.read, not known)) else ""


def _starts_item(text: str) -> bool:
    return any((_ITEM.match(text), looks_like_heading(text), find_heading(text)))


def _cites(line: Line, following: Line) -> bool:
    """`… 사람은 취업규칙` / `제15조(연차휴가) 기준에 따라 …`: 끝나지 않은 문장 뒤의 별표 · 장 · 조문은 제목이 아님.
    제목으로 보면 문장이 끊기고 뒤의 글이 틀린 조문 아래로 감. 마침표 없는 항목 다음의 진짜 제목은 번호가 이어지거나 글자 크기가 다름."""
    if following.in_turn or _ENDED.search(line.text):
        return False
    if abs(line.main_size - following.main_size) >= SAME_SIZE:
        return False
    if not _numbered(following.text)[0] or names_only(following.text):  # 번호가 없는 부칙은 문장 속의 언급과 가를 수 없어 제목으로 둠
        return False
    found = find_heading(following.text)
    return found.level is not None or bool(found.rest)  # `제15조(연차휴가)` 뿐인 줄은 제목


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
