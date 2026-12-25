"""글이 들어 있을 수 있는 자리의 목록. 변환기(`docx.py` · `hwpx.py`)와 따로 둠.

변환기가 어떤 자리를 빠뜨리면 여기 적힌 조각이 표시 없이 남아 실패합니다. 새 자리를 알게 되면 여기에 먼저 더합니다.
"""
import re
from collections.abc import Callable, Iterable, Iterator
from xml.etree.ElementTree import Element

type LeftOut = tuple[tuple[re.Pattern[str], str | None], ...]
DOCX_TRACKED = frozenset({"w:ins", "w:del", "w:moveFrom", "w:moveTo", "w:cellIns", "w:cellDel", "w:cellMerge", "w:delText"})
HWPX_TRACKED = frozenset({"hp:insertBegin", "hp:deleteBegin"})

# 부분(압축 안의 파일)마다 하는 일. 여기 없는 XML 에 글이 있으면 빠진 것
DOCX_PARTS = re.compile(r"word/.*\.xml")
DOCX_READ = re.compile(r"word/(document|footnotes|endnotes|styles|numbering)\.xml")  # 변환기가 읽음
DOCX_LEFT_OUT: LeftOut = (  # (이름, 경고)
    (re.compile(r"word/(header|footer)\d*\.xml"), "HEADER_FOOTER"),
    (re.compile(r"word/comments\w*\.xml"), "COMMENT"),
    (re.compile(r"word/glossary/.*\.xml"), None),  # 문서에 보이지 않는 상용구
    (re.compile(r"word/(diagrams|charts)/.*\.xml"), None),  # 그 자리의 [그림] 이 알림
)
HWPX_PARTS = re.compile(r"(Contents|Chart)/.*\.xml")
HWPX_SECTION = re.compile(r"Contents/section\d+\.xml")
HWPX_READ = re.compile(r"Contents/(section\d+|header)\.xml")
HWPX_LEFT_OUT: LeftOut = ((re.compile(r"Contents/masterpage\d*\.xml", re.I), "HEADER_FOOTER"), (re.compile(r"Chart/.*\.xml"), None))

_DOCX_TEXT = frozenset({"w:t", "m:t", "a:t"})
# 견줄 글은 없지만 말없이 지나치면 안 되는 자리: 기호, 양식의 고른 값, 그림, 끼운 것
_DOCX_MARKS = frozenset({"w:sym", "w:checkBox", "w:ddList", "pic:pic", "v:imagedata", "c:chart", "cx:chart", "dgm:relIds", "o:OLEObject", "w:altChunk", "w:subDoc"})
_HWPX_TEXT = frozenset({"hp:t", "hp:mainText", "hp:subText", "hp:script", "hp:text"})
_HWPX_MARKS = frozenset({"hp:pic", "hp:ole", "hp:chart", "hp:video"})
_HWPX_ATTRIBUTES = {"hp:compose": "composeText", "hp:textart": "text", "hp:btn": "caption", "hp:radioBtn": "caption",
                    "hp:checkBtn": "caption", "hp:comboBox": "selectedValue"}


def docx_places(unit: Element) -> Iterator[tuple[Element, str]]:
    return _places(unit, _docx_text, _DOCX_MARKS)


def hwpx_places(unit: Element) -> Iterator[tuple[Element, str]]:
    return _places(unit, _hwpx_text, _HWPX_MARKS)


def _places(unit: Element, text_of: Callable[[Element], str], marks: frozenset[str]) -> Iterator[tuple[Element, str]]:
    for el in unit.iter():
        text = text_of(el)
        if text.strip() or el.tag in marks:
            yield el, text


def _docx_text(el: Element) -> str:
    if el.tag in _DOCX_TEXT:
        return el.text or ""
    return "-" if el.tag == "w:noBreakHyphen" else el.get("string", "") if el.tag == "v:textpath" else ""


def _hwpx_text(el: Element) -> str:
    """글 안의 끊지 않는 하이픈은 글자가 아니라 요소로 적혀 있음."""
    if el.tag not in _HWPX_TEXT:
        return el.get(_HWPX_ATTRIBUTES.get(el.tag, ""), "")
    return "".join((el.text or "", *("-" * (child.tag == "hp:hyphen") + "".join(child.itertext()) + (child.tail or "") for child in el)))


def tracked(unit: Element, tags: frozenset[str]) -> bool:
    return any(el.tag in tags for el in unit.iter())


def others(names: Iterable[str], parts: re.Pattern[str], read: re.Pattern[str]) -> list[str]:
    """글이 들 수 있는 부분 가운데 변환기가 읽지 않는 것."""
    return [name for name in names if parts.fullmatch(name) and not read.fullmatch(name)]
