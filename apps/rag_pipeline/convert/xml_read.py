"""믿을 수 없는 XML 을 흘려 읽음: 푼 바이트를 세며 끊고, 첫 요소 앞의 DOCTYPE 을 거부하고, 이름을 짧은 앞가지로 맞춤.

`iterparse` 에는 DOCTYPE 을 거부하는 처리기를 끼울 수 없어 같은 바이트를 `expat` 에도 먹입니다. 글자로 찾으면 UTF-16 에서 놓칩니다.
"""
import io
import re
from collections.abc import Iterator
from typing import IO
from xml.etree import ElementTree
from xml.parsers import expat

from rag_pipeline.convert.errors import ConvertError

MAX_DEPTH = 200  # 요소가 겹친 깊이. 표 안의 표 안의 글상자도 100 을 넘지 않음
_BLOCK = 1 << 16
# 이름공간의 마지막 마디로 가름: Word 는 보통 꼴과 엄격(Strict) 꼴, 한글은 2011 · 2016 · 2024 판의 주소가 다름
_OFFICE = {"wordprocessingml/main": "w", "drawingml/main": "a", "officeDocument/math": "m", "drawingml/chart": "c",
           "drawingml/diagram": "dgm", "drawingml/picture": "pic", "officeDocument/relationships": "r"}
_EXACT = {"http://schemas.openxmlformats.org/markup-compatibility/2006": "mc", "urn:schemas-microsoft-com:vml": "v", "urn:schemas-microsoft-com:office:office": "o",
          "http://schemas.microsoft.com/office/word/2010/wordml": "w14", "http://schemas.microsoft.com/office/drawing/2014/chartex": "cx", "http://www.w3.org/XML/1998/namespace": "xml"}
_HANGUL = {"paragraph": "hp", "section": "hs", "head": "hh", "core": "hc", "master-page": "hm"}


class Budget:
    """한 문서에서 읽을 수 있는 XML 의 남은 바이트."""

    def __init__(self, left: int):
        self.left = left

    def take(self, size: int) -> None:
        self.left -= size
        if self.left < 0:
            raise ConvertError("TOO_LARGE")


class _Guarded(io.RawIOBase):
    def __init__(self, raw: IO[bytes], budget: Budget):
        self._raw, self._budget = raw, budget
        self._probe: expat.XMLParserType | None = expat.ParserCreate()
        self._probe.StartDoctypeDeclHandler = self._refuse
        self._probe.StartElementHandler = self._seen_root
        self._root = False

    def _refuse(self, *_: object) -> None:
        raise ConvertError("UNSAFE_XML")

    def _seen_root(self, *_: object) -> None:
        self._root = True

    def read(self, size: int = -1) -> bytes:
        data = self._raw.read(_BLOCK if size is None or size < 0 else min(size, _BLOCK))
        self._budget.take(len(data))
        if self._probe:
            self._probe.Parse(data, not data)  # 다 읽었으면 끝을 알림: expat 은 큰 조각(긴 주석)의 해석을 끝까지 미룸
            if self._root:  # DOCTYPE 은 첫 요소보다 앞에만 올 수 있음
                self._probe = None
        return data


def short_name(name: str) -> str:
    """`{주소}이름` → `w:p`. 모르는 이름공간은 `?:이름`."""
    if not name.startswith("{"):
        return name
    uri, _, local = name[1:].partition("}")
    return f"{_prefix(uri)}:{local}"


def _prefix(uri: str) -> str:
    if uri in _EXACT:
        return _EXACT[uri]
    parts = uri.split("/")
    if "hwpml" in uri or "owpml" in uri:
        return _HANGUL.get(parts[-1], "?")
    if parts[2:3] in (["schemas.openxmlformats.org"], ["purl.oclc.org"]):
        words = [part for part in parts[3:] if part != "ooxml" and not part.isdigit()]
        return _OFFICE.get("/".join(words[-2:]), "?")
    return "?"


def elements(raw: IO[bytes], depth: int, budget: Budget) -> Iterator[ElementTree.Element]:
    """`depth`(뿌리가 1) 깊이의 요소를 다 읽은 차례로 내고, 다음으로 넘어가면 트리에서 뗌."""
    try:
        yield from _finished(ElementTree.iterparse(_Guarded(raw, budget), events=("start", "end")), depth)
    except (ElementTree.ParseError, expat.ExpatError, LookupError, UnicodeError):
        raise ConvertError("BROKEN") from None


def _finished(events: Iterator[tuple[str, ElementTree.Element]], depth: int) -> Iterator[ElementTree.Element]:
    names: dict[str, str] = {}
    stack: list[ElementTree.Element] = []
    for event, el in events:
        if event == "start":
            _shorten(el, names)
            stack.append(el)
            _refuse_deep(stack)
            continue
        stack.pop()
        if len(stack) == depth - 1:
            yield el
        if 0 < len(stack) < depth:
            stack[-1].remove(el)


def _refuse_deep(stack: list[ElementTree.Element]) -> None:
    if len(stack) > MAX_DEPTH:
        raise ConvertError("BROKEN")


def _shorten(el: ElementTree.Element, names: dict[str, str]) -> None:
    for name in (el.tag, *el.attrib):
        if name not in names:
            names[name] = short_name(name)
    el.tag = names[el.tag]
    if el.attrib:
        el.attrib = {names[key]: value for key, value in el.attrib.items()}


def every(el: ElementTree.Element, path: str) -> list[ElementTree.Element]:
    """`w:pPr/w:numPr` 처럼 짧은 이름의 길. `Element.findall` 은 `w:` 를 이름공간 앞가지로 읽어 쓸 수 없음."""
    found = [el]
    for tag in path.split("/"):
        found = [child for parent in found for child in parent if child.tag == tag]
    return found


def first(el: ElementTree.Element, path: str) -> ElementTree.Element | None:
    return next(iter(every(el, path)), None)


def whole(text: str | None, default: int = 0) -> int:
    """속성에 적힌 정수. 없거나 숫자가 아니면 `default`."""
    return int(text) if text and re.fullmatch(r"-?\d{1,9}", text) else default
