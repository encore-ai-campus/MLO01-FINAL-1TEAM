"""Word 의 모양과 자동 번호: 문단의 번호를 계산하고, 숨긴 글 · 차례 모양을 알아봄."""
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

from rag_pipeline.convert.errors import Notices
from rag_pipeline.convert.numbers import shape
from rag_pipeline.convert.package import Package
from rag_pipeline.convert.xml_read import every, first, whole

_OFF = ("0", "false", "off")
_BASED_ON_DEPTH = 20


def value(el: Element | None, path: str) -> str | None:
    found = first(el, path) if el is not None else None
    return found.get("w:val") if found is not None else None


def switched_on(el: Element | None, path: str) -> bool | None:
    """켜고 끄는 속성. 적혀 있지 않으면 None."""
    found = first(el, path) if el is not None else None
    return None if found is None else found.get("w:val", "1") not in _OFF


class Styles:
    def __init__(self, package: Package):
        styles = [el for el in package.optional("word/styles.xml", 2) if el.tag == "w:style"]
        self._styles = {el.get("w:styleId", ""): el for el in styles}
        defaults = [el for el in styles if el.get("w:default", "0") not in _OFF]
        self._default = next((el.get("w:styleId", "") for el in defaults if el.get("w:type") == "paragraph"), "")

    def _chain(self, style_id: str | None) -> Iterator[Element]:
        for _ in range(_BASED_ON_DEPTH):  # 서로를 가리키는 고리에서도 끝나게
            style = self._styles.get(style_id or "")
            if style is None:
                return
            yield style
            style_id = value(style, "w:basedOn")

    def is_toc(self, paragraph: Element) -> bool:
        style = self._styles.get(value(paragraph, "w:pPr/w:pStyle") or "")
        return (value(style, "w:name") or "").lower().startswith("toc ")

    def hidden(self, run: Element, paragraph: Element | None) -> bool:
        """글자 → 글자 모양 → 문단 모양 차례로, 처음 적힌 것을 따름."""
        if (own := switched_on(run, "w:rPr/w:vanish")) is not None:
            return own
        paragraph_style = value(paragraph, "w:pPr/w:pStyle") or self._default
        styles = (*self._chain(value(run, "w:rPr/w:rStyle")), *self._chain(paragraph_style))
        return next((found for style in styles if (found := switched_on(style, "w:rPr/w:vanish")) is not None), False)

    def number_of(self, paragraph: Element) -> tuple[str, int] | None:
        """(번호 정의, 수준). 문단에 적힌 것이 모양보다 먼저고, 번호 정의 0 은 번호를 끈 것."""
        own = first(paragraph, "w:pPr/w:numPr")
        number, level = value(own, "w:numId"), value(own, "w:ilvl")
        for style in self._chain(value(paragraph, "w:pPr/w:pStyle") or self._default):
            number = number or value(style, "w:pPr/w:numPr/w:numId")
            level = level or value(style, "w:pPr/w:numPr/w:ilvl")
        return (number, min(max(whole(level), 0), 8)) if number and number != "0" else None


@dataclass
class _Definition:
    levels: dict[int, Element] = field(default_factory=dict)
    counts: dict[int, int] = field(default_factory=dict)


class Numbering:
    def __init__(self, package: Package, notices: Notices):
        self._notices = notices
        self._definitions: dict[str, _Definition] = {}
        self._links: dict[str, str] = {}
        self._numbers: dict[str, Element] = {}
        self._started: set[str] = set()
        named: dict[str, str] = {}
        for el in package.optional("word/numbering.xml", 2):
            if el.tag == "w:num":
                self._numbers[el.get("w:numId", "")] = el
            elif el.tag == "w:abstractNum":
                own = el.get("w:abstractNumId", "")
                self._definitions[own] = _Definition({whole(level.get("w:ilvl")): level for level in every(el, "w:lvl")})
                named[value(el, "w:styleLink") or f"\0{own}"] = own
                self._links[own] = value(el, "w:numStyleLink") or ""
        self._links = {own: named[link] for own, link in self._links.items() if link in named}

    def label(self, number_id: str, level: int) -> str:
        """이 문단 앞에 붙는 번호. 부를 때마다 하나씩 셈."""
        number = self._numbers.get(number_id)
        own = value(number, "w:abstractNumId") or ""
        definition = self._definitions.get(self._links.get(own, own))
        if definition is None or level not in self._levels(number, definition):
            return ""
        levels = self._levels(number, definition)
        self._restart(number_id, number, definition)
        counts = definition.counts
        for upper in range(level):  # 앞 수준이 한 번도 안 나왔으면 시작 값으로 봄
            counts.setdefault(upper, self._start(levels.get(upper)))
        counts[level] = counts[level] + 1 if level in counts else self._start(levels[level])
        for lower in [k for k in counts if k > level and value(levels.get(k), "w:lvlRestart") != "0"]:
            del counts[lower]
        return self._text(levels, level, counts)

    def _restart(self, number_id: str, number: Element, definition: _Definition) -> None:
        if number_id in self._started:
            return
        self._started.add(number_id)
        for override in every(number, "w:lvlOverride"):
            if (start := value(override, "w:startOverride")) is not None:
                level = whole(override.get("w:ilvl"))
                definition.counts = {k: v for k, v in definition.counts.items() if k < level} | {level: whole(start) - 1}

    @staticmethod
    def _levels(number: Element, definition: _Definition) -> dict[int, Element]:
        changed = {whole(o.get("w:ilvl")): first(o, "w:lvl") for o in every(number, "w:lvlOverride")}
        return definition.levels | {k: v for k, v in changed.items() if v is not None}

    @staticmethod
    def _start(level: Element | None) -> int:
        return whole(value(level, "w:start"), 1)

    def _text(self, levels: dict[int, Element], level: int, counts: dict[int, int]) -> str:
        kind = value(levels[level], "w:numFmt") or "decimal"
        if kind == "none":
            return ""
        if kind == "bullet":
            return "- "
        digits_only = switched_on(levels[level], "w:isLgl")

        def shown(found: re.Match) -> str:
            at = int(found[1]) - 1
            name = "decimal" if digits_only else value(levels.get(at), "w:numFmt") or "decimal"
            text = shape(counts.get(at, 1), name)
            if text is None:
                self._notices.add("NUMBER_SHAPE")
            return text if text is not None else str(counts.get(at, 1))

        text = re.sub(r"%([1-9])", shown, value(levels[level], "w:lvlText") or "")
        return text + ("" if value(levels[level], "w:suff") == "nothing" or not text else " ")
