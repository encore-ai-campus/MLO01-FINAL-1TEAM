"""문단과 표 → Markdown. 차례를 빼고, 장 · 조 제목을 떼고, Markdown 을 깨는 글자를 바꿔 씀."""
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace

from rag_pipeline.clauses import path_of, push_hash, stacked
from rag_pipeline.convert.blocks import PRIVATE_USE, Block
from rag_pipeline.convert.errors import MAX_MARKDOWN_CHARS, ConvertError, Notices
from rag_pipeline.convert.headings import (
    ATTACHED, SUPPLEMENT, Heading, find_heading, heading_of, join_name, looks_like_heading, names_previous, number_only)
from rag_pipeline.convert.toc import toc_lines

_PRIVATE = re.compile(f"[{PRIVATE_USE}]")


@dataclass(frozen=True)
class Written:
    """`everything` 은 빼기로 한 차례 줄까지 제자리에 둔 글. 빠짐 검사가 봄."""
    markdown: str
    everything: str


def write(blocks: list[Block], notices: Notices) -> Written:
    lines = list(_with_names(_lines(blocks)))
    skipped = toc_lines(lines)
    notices.add("TOC", len(skipped))
    notices.add("UNREADABLE", sum(len(_PRIVATE.findall(block.text)) for block in lines))  # PDF 는 읽으면서 이미 다른 글자로 바꾸고 셈
    writer = _Writer(notices)
    everything: list[str] = []
    for i, block in enumerate(lines):
        if i in skipped:
            everything.append(block.text)
            continue
        start = len(writer.parts)
        writer.add(block)
        everything += writer.parts[start:]
    markdown = "\n\n".join(writer.parts)
    if len(markdown) > MAX_MARKDOWN_CHARS:
        raise ConvertError("TOO_LARGE")
    return Written(markdown + "\n" if markdown else "", "\n".join(everything))


def _lines(blocks: list[Block]) -> Iterator[Block]:
    """빈 문단을 빼고, 문단 안의 줄바꿈 뒤에서 조문이 시작하면 거기서 나눔."""
    for block in blocks:
        if block.quoted or block.rows is not None:
            yield block
            continue
        first, *others = _parts(block)
        yield replace(block, text="\n".join(first))
        yield from (Block("\n".join(part), toc=block.toc) for part in others)


def _parts(block: Block) -> list[list[str]]:
    lines = [line for line in map(str.strip, block.text.split("\n")) if line]
    parts, title_before = [lines[:1]], _is_title(lines[0]) or heading_of(replace(block, text=lines[0])) is not None
    for line in lines[1:]:
        title = _is_title(line)
        if title or title_before:
            parts.append([])
        parts[-1].append(line)
        title_before = title
    return parts


def _is_title(line: str) -> bool:
    return find_heading(line) is not None or number_only(line)


def _with_names(lines: Iterator[Block]) -> Iterator[Block]:
    """`제N조` 만 있는 줄에 다음 줄의 이름을 붙임."""
    waiting: Block | None = None
    for block in lines:
        plain_text = block.rows is None and not block.quoted
        if waiting is not None and plain_text and names_previous(block.text):
            yield Block(join_name(waiting.text, block.text), toc=waiting.toc)
            waiting = None
            continue
        if waiting is not None:
            yield waiting
        waiting = block if plain_text and number_only(block.text) else None
        if waiting is None:
            yield block
    if waiting is not None:
        yield waiting


class _Writer:
    def __init__(self, notices: Notices):
        self.parts: list[str] = []
        self._notices = notices
        self._levels: dict[int, str] = {}

    def add(self, block: Block) -> None:
        if block.rows is not None:
            cells = {cell for row in block.rows for cell in row}
            self._notices.add("HEADING_IN_TABLE", sum(find_heading(cell) is not None for cell in cells))  # 나누지 않으므로 검수자에게 알림
            self.parts.append(_table(block.rows))
        elif heading := heading_of(block):
            self._heading(heading)
        else:
            self._notices.add("UNUSED_HEADING", not block.quoted and looks_like_heading(block.text))
            self.parts.append(_body(block.text))

    def _heading(self, heading: Heading) -> None:
        if heading.level is None:
            self.parts.append(f"### {heading.title}")
        elif heading.level in (SUPPLEMENT, ATTACHED):
            self._levels = {}
            self.parts.append(f"## {heading.title}")
        else:
            self._levels = stacked(self._levels, heading.level, heading.title)
            self.parts.append(f"## {path_of(self._levels)}")
        if heading.rest:
            self.add(Block(heading.rest)) if heading.level is not None else self.parts.append(_body(heading.rest))


def _body(text: str) -> str:
    """줄 첫머리의 `#` 은 제목, `|` 는 표로 읽히므로 바꿔 씀."""
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n"))
    return "\n".join(re.sub(r"^\|", r"\\|", push_hash(line)) for line in lines if line)


def _table(rows: tuple[tuple[str, ...], ...]) -> str:
    shown = ["| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in rows]
    return "\n".join([shown[0], "|" + " --- |" * len(rows[0]), *shown[1:]])
