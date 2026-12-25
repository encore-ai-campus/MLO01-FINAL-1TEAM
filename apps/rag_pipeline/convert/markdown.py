"""문단과 표 → Markdown. 차례를 빼고, 장 · 조 제목을 떼고, Markdown 을 깨는 글자를 바꿔 씀."""
import re
from collections.abc import Iterator
from dataclasses import dataclass

from rag_pipeline.clauses import path_of, push_hash, stacked
from rag_pipeline.convert.blocks import Block
from rag_pipeline.convert.errors import MAX_MARKDOWN_CHARS, ConvertError, Notices
from rag_pipeline.convert.headings import (
    ATTACHED, SUPPLEMENT, TOC_LEADER, Heading, find_heading, join_name, looks_like_heading, names_previous, number_only)

_TOC_GAP = re.compile(r"(?:\s{3,}|\t\s*)\d{1,4}$")  # 점선 없이 벌려 쓴 꼴은 장 · 조로 시작하는 줄에만
_TOC_TITLE = re.compile(r"[<\[【]?\s*(?:목\s*차|차\s*례)\s*[>\]】]?")
TOC_RUN = 3  # 본문 없이 제목만 이어진 줄이 이만큼이고 뒤에 같은 제목이 또 나오면 차례


@dataclass(frozen=True)
class Written:
    """`everything` 은 빼기로 한 차례 줄까지 제자리에 둔 글. 빠짐 검사가 봄."""
    markdown: str
    everything: str


def write(blocks: list[Block], notices: Notices) -> Written:
    lines = list(_with_names(_lines(blocks)))
    skipped = _toc(lines)
    notices.add("TOC", len(skipped))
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
        if block.rows is not None:
            yield block
        else:
            yield from (Block("\n".join(part), toc=block.toc) for part in _parts(block.text))


def _parts(text: str) -> list[list[str]]:
    parts: list[list[str]] = []
    title_before = True
    for line in filter(None, map(str.strip, text.split("\n"))):
        title = bool(find_heading(line)) or number_only(line)
        if title or title_before:
            parts.append([])
        parts[-1].append(line)
        title_before = title
    return parts


def _with_names(lines: Iterator[Block]) -> Iterator[Block]:
    """`제N조` 만 있는 줄에 다음 줄의 이름을 붙임."""
    waiting: Block | None = None
    for block in lines:
        if waiting is not None and names_previous(block.text):  # 표의 글은 비어 있음
            yield Block(join_name(waiting.text, block.text), toc=waiting.toc)
            waiting = None
            continue
        if waiting is not None:
            yield waiting
        waiting = block if number_only(block.text) else None
        if waiting is None:
            yield block
    if waiting is not None:
        yield waiting


def _toc(lines: list[Block]) -> set[int]:
    """차례로 볼 줄의 자리: 원본이 밝힌 것, 쪽 번호로 끝나는 제목 줄, 뒤에 다시 나오는 제목만의 묶음."""
    skipped = {i for i, block in enumerate(lines) if _is_toc_line(block)}
    found = [(i, heading) for i, block in enumerate(lines) if i not in skipped and (heading := find_heading(block.text))]
    last = {heading.title: i for i, heading in found}
    for run in _runs([(i, heading.title) for i, heading in found if not heading.rest]):
        if len(run) >= TOC_RUN and all(last[title] > run[-1][0] for _, title in run):
            skipped.update(i for i, _ in run)
    return skipped | {i for i, block in enumerate(lines) if _TOC_TITLE.fullmatch(block.text) and skipped & {i + 1, i + 2, i + 3}}


def _is_toc_line(block: Block) -> bool:
    if block.toc or TOC_LEADER.search(block.text):
        return True
    return looks_like_heading(block.text) and bool(_TOC_GAP.search(block.text))


def _runs(items: list[tuple[int, str]]) -> Iterator[list[tuple[int, str]]]:
    run: list[tuple[int, str]] = []
    for item in items:
        if run and item[0] != run[-1][0] + 1:
            yield run
            run = []
        run.append(item)
    if run:
        yield run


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
        elif heading := find_heading(block.text):
            self._heading(heading)
        else:
            self._notices.add("UNUSED_HEADING", looks_like_heading(block.text))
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
