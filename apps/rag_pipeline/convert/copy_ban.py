"""복사를 막아 둔 문서는 읽지 않음: 머리글 · 바닥글에 찍힌 `복사 금지`. PDF 의 복사 제한 설정은 `pdf.py` 가 봄.

본문은 보지 않음: 복사를 금지한다고 적은 보안 규정까지 막히면 안 됨. Word · 한글은 머리글이 따로 적혀 있고, PDF 와 스캔본은 자리로 가림.
"""
import statistics
from collections.abc import Collection, Iterable, Iterator, Sequence

from rag_pipeline.convert.errors import ConvertError
from rag_pipeline.convert.headings import looks_like_heading
from rag_pipeline.convert.pdf_lines import PARAGRAPH_GAP, Line

TITLE_SCALE = 1.2  # 본문보다 이만큼 큰 줄은 문서의 제목(`문서 복사 금지 지침`)


def check_marks(marks: Iterable[str], words: Collection[str]) -> None:
    """`words` 는 회사 설정 `upload_formats.copy_ban_words`. 빈칸은 무시하고 견줌."""
    wanted = [_closed(word) for word in words]
    if any(word in _closed(mark) for mark in marks for word in wanted):
        raise ConvertError("COPY_FORBIDDEN")


def margin_marks(lines: Sequence[Line]) -> Iterator[str]:
    """한 쪽에서 머리글 · 바닥글이 놓이는 높이에 있고 본문과 떨어진 글. 본문이 그 높이에서 시작하거나 끝나는 쪽이 많음.
    shortcut: 본문에 바짝 붙은 머리글은 세 쪽 넘게 되풀이될 때만(`without_margins`), 표로 그린 머리글과 비스듬히 찍은 글은 보지 못함, 그런 문서가 오면 자리를 더 봄."""
    body = [line.bottom - line.top for line in lines if not line.in_margin]
    tallest = statistics.median(body) * TITLE_SCALE if body else float("inf")
    for group in _groups(sorted(lines, key=lambda line: line.top)):
        if all(line.in_margin and line.bottom - line.top <= tallest and not looks_like_heading(line.text) for line in group):
            yield "".join(line.text for line in group)


def _groups(lines: Iterable[Line]) -> Iterator[list[Line]]:
    """위아래로 붙은 줄끼리."""
    group: list[Line] = []
    for line in lines:
        if group and line.top - group[-1].bottom > PARAGRAPH_GAP * line.size:
            yield group
            group = []
        group.append(line)
    if group:
        yield group


def _closed(text: str) -> str:
    return "".join(text.split()).casefold()
