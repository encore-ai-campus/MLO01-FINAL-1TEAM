"""복사를 막아 둔 문서는 읽지 않음: 머리글 · 바닥글에 찍힌 `복사 금지`. PDF 의 복사 제한 설정은 `pdf.py` 가 봄.

본문은 보지 않음: 복사를 금지한다고 적은 보안 규정까지 막히면 안 됨. `words` 는 회사 설정 `upload_formats.copy_ban_words` 이고 빈칸은 무시하고 견줌.
"""
import unicodedata
from collections.abc import Collection, Iterable

from rag_pipeline.convert.blocks import plain
from rag_pipeline.convert.errors import ConvertError
from rag_pipeline.convert.pdf_lines import Line, repeated_in_margins


def check_marks(marks: Iterable[str], words: Collection[str]) -> None:
    """Word · 한글은 머리글 · 바닥글이 따로 적혀 있음."""
    wanted = [w for word in words if (w := _closed(word))]
    if any(word in _closed(mark) for mark in marks for word in wanted):
        raise ConvertError("COPY_FORBIDDEN")


def check_pages(pages: list[list[Line]], words: Collection[str]) -> None:
    """PDF 와 스캔본은 자리로 가림: 머리글 · 바닥글이 놓이는 높이에 있고, 다른 쪽의 같은 높이에도 있거나 같은 금지어가 두 쪽 이상 여백에 나오거나 그 줄이 그 말뿐일 때.
    shortcut: 한 쪽뿐인 PDF 의 `대외비 · 복사 금지` 와 비스듬히 찍은 글은 보지 못함, 그런 문서가 오면 회사가 그 줄을 말의 목록에 더함."""
    wanted = {w for word in words if (w := _closed(word))}
    if not wanted:
        return
    found = [(number, line) for number, lines in enumerate(pages) for line in lines if line.in_margin and any(word in _closed(line.text) for word in wanted)]
    if any(_closed(line.text) in wanted for _, line in found) or _repeated_word(found, wanted):
        raise ConvertError("COPY_FORBIDDEN")
    if repeated_in_margins(pages, found):
        raise ConvertError("COPY_FORBIDDEN")


def _repeated_word(found: list[tuple[int, Line]], wanted: set[str]) -> bool:
    return any(len({number for number, line in found if word in _closed(line.text)}) >= 2 for word in wanted)


def _closed(text: str) -> str:
    cleaned = "".join(ch for ch in plain(text) if unicodedata.category(ch) != "Cf")
    return "".join(cleaned.split()).casefold()
