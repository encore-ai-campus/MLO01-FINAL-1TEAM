"""한글(.hwpx) → 문단과 표. 머리글 · 각주 · 숨은 설명이 본문 XML 안에 섞여 있어 자리마다 가름."""
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

from rag_pipeline.convert import places
from rag_pipeline.convert.blocks import IMAGE, Block, Cell, flat, plain, table
from rag_pipeline.convert.errors import ConvertError, Notices
from rag_pipeline.convert.hwpx_styles import Numbering
from rag_pipeline.convert.ledger import Ledger
from rag_pipeline.convert.package import Package
from rag_pipeline.convert.xml_read import every, first, whole

_SKIPPED = frozenset({"hp:secPr", "hp:linesegarray", "hp:parameters", "hp:shapeComment", "hp:metaTag"})
# 글 안에 끼어 있는 표시. 나머지(형광펜 · 제목 표시)는 글이 아니고, 뒤에 이어지는 글만 있음
_IN_TEXT = {"hp:tab": "\t", "hp:lineBreak": "\n", "hp:nbSpace": " ", "hp:fwSpace": " ", "hp:hyphen": "-"}


@dataclass
class _Inline:
    parts: list[str] = field(default_factory=list)
    later: list[Callable[[], list[Block]]] = field(default_factory=list)
    guide: int | None = None  # 열린 누름틀이 시작한 자리


def read_hwpx(package: Package, notices: Notices) -> tuple[Iterator[Block], Ledger]:
    reader = _Hwpx(package, notices)
    return reader.blocks(), reader.ledger


class _Hwpx:
    def __init__(self, package: Package, notices: Notices):
        self._package, self._notices = package, notices
        self.ledger = Ledger(places.hwpx_places, notices)
        self._numbering = Numbering(package, notices)
        self._note_count = 0
        self._rules: dict[str, Callable[[Element, _Inline], None]] = {
            "hp:t": self._text, "hp:script": self._formula, "hp:dutmal": self._ruby, "hp:text": self._text,
            "hp:compose": self._attribute("composeText", "OVERLAP"), "hp:textart": self._attribute("text", "WORD_ART"),
            "hp:btn": self._attribute("caption", None), "hp:radioBtn": self._attribute("caption", None),
            "hp:checkBtn": self._attribute("caption", None), "hp:comboBox": self._attribute("selectedValue", None),
            "hp:tbl": lambda el, out: out.later.append(lambda: self._table(el)),
            "hp:drawText": lambda el, out: out.later.append(lambda: self._container(el)),
            "hp:caption": lambda el, out: out.later.append(lambda: self._container(el)),
            "hp:header": self._left_out("HEADER_FOOTER"), "hp:footer": self._left_out("HEADER_FOOTER"),
            "hp:hiddenComment": self._left_out("COMMENT"), "hp:footNote": self._note, "hp:endNote": self._note,
            "hp:fieldBegin": self._field_begin, "hp:fieldEnd": self._field_end, "hp:autoNum": self._auto_number,
            "hp:pic": self._object("IMAGE"), "hp:ole": self._object("EMBEDDED"), "hp:chart": self._object("CHART"),
            "hp:video": self._object("EMBEDDED"), "hp:switch": self._switch,
        }

    def blocks(self) -> Iterator[Block]:
        sections = [name for name in self._package.names if places.HWPX_SECTION.fullmatch(name)]
        if not sections:
            raise ConvertError("BROKEN")
        for name in sorted(sections, key=lambda name: int(re.sub(r"\D", "", name))):
            for unit in self._package.elements(name, 2):
                self._open(unit)
                yield from self._container_child(unit)
                self.ledger.close()
        self.ledger.other_parts(self._package, places.others(self._package.names, places.HWPX_PARTS, places.HWPX_READ), places.HWPX_LEFT_OUT)

    def _open(self, unit: Element) -> None:
        if places.tracked(unit, places.HWPX_TRACKED):
            raise ConvertError("TRACKED_CHANGES")
        self.ledger.open(unit)

    def _container(self, el: Element) -> list[Block]:
        return [block for child in el for block in self._container_child(child)]

    def _container_child(self, el: Element) -> list[Block]:
        return self._paragraph(el) if el.tag == "hp:p" else [] if el.tag in _SKIPPED else self._container(el)

    def _paragraph(self, el: Element) -> list[Block]:
        if (section := first(el, "hp:run/hp:secPr")) is not None:
            self._numbering.outline = section.get("outlineShapeIDRef", self._numbering.outline)
        label = self._numbering.label(el)
        out = _Inline()
        for child in el:
            self._walk(child, out)
        text = plain("".join(out.parts))
        blocks = [Block(label + text.strip())] if text.strip() else []
        for more in out.later:
            blocks += more()
        return blocks

    def _table(self, el: Element) -> list[Block]:
        caption = [block for child in every(el, "hp:caption") for block in self._container(child)]
        cells = []
        for tc in every(el, "hp:tr/hp:tc"):
            address, span = first(tc, "hp:cellAddr"), first(tc, "hp:cellSpan")
            if address is None:
                raise ConvertError("BROKEN")
            rows, columns = (max(1, whole(span.get(name), 1)) if span is not None else 1 for name in ("rowSpan", "colSpan"))
            row, column = (max(0, whole(address.get(name))) for name in ("rowAddr", "colAddr"))
            cells.append(Cell(row, column, rows, columns, [block for sub in every(tc, "hp:subList") for block in self._container(sub)]))
        return caption + table(cells)

    # ---- 문단 안

    def _walk(self, el: Element, out: _Inline) -> None:
        if rule := self._rules.get(el.tag):
            rule(el, out)
        elif el.tag not in _SKIPPED:
            for child in el:
                self._walk(child, out)

    def _text(self, el: Element, out: _Inline) -> None:
        self.ledger.use(el)
        out.parts.append(el.text or "")
        for child in el:
            out.parts += [_IN_TEXT.get(child.tag, ""), *child.itertext(), child.tail or ""]

    def _formula(self, el: Element, out: _Inline) -> None:
        self._notices.add("FORMULA")
        self._text(el, out)

    def _ruby(self, el: Element, out: _Inline) -> None:
        self._notices.add("RUBY")
        for name, before, after in (("hp:mainText", "", ""), ("hp:subText", "(", ")")):
            for part in every(el, name):
                out.parts.append(before)
                self._text(part, out)
                out.parts.append(after)

    def _attribute(self, name: str, notice: str | None) -> Callable[[Element, _Inline], None]:
        def shown(el: Element, out: _Inline) -> None:
            self.ledger.use(el)
            if notice:
                self._notices.add(notice)
            out.parts.append(el.get(name, ""))
            for child in el:
                self._walk(child, out)
        return shown

    def _left_out(self, reason: str) -> Callable[[Element, _Inline], None]:
        return lambda el, out: self.ledger.drop(el, reason) and None

    def _object(self, reason: str) -> Callable[[Element, _Inline], None]:
        def left_out(el: Element, out: _Inline) -> None:
            for caption in every(el, "hp:caption"):  # 그림 제목은 글이라 실음
                out.later.append(lambda caption=caption: self._container(caption))
            for child in el:
                if child.tag != "hp:caption":
                    self.ledger.drop(child, None)
            self.ledger.leave(el, reason)
            out.parts.append(IMAGE)
        return left_out

    def _switch(self, el: Element, out: _Inline) -> None:
        """판마다 다르게 적은 같은 내용. 글이 있는 첫째 것만."""
        chosen = next((child for child in el if any(places.hwpx_places(child))), None)
        for child in el:
            if child is chosen:
                self._walk(child, out)
            else:
                self.ledger.drop(child, None)

    def _field_begin(self, el: Element, out: _Inline) -> None:
        if el.get("type") == "MEMO":
            self.ledger.drop(el, "COMMENT")
        if el.get("type") == "CLICK_HERE":
            out.guide = len(out.parts)

    def _field_end(self, el: Element, out: _Inline) -> None:
        if out.guide is not None and not "".join(out.parts[out.guide:]).strip():
            self._notices.add("PLACEHOLDER")
        out.guide = None

    def _auto_number(self, el: Element, out: _Inline) -> None:
        if el.get("numType") not in ("PAGE", "TOTAL_PAGE", "FOOTNOTE", "ENDNOTE"):  # 각주 번호는 우리가 매긴 번호로 씀
            out.parts.append(el.get("num", ""))

    def _note(self, el: Element, out: _Inline) -> None:
        self._note_count += 1
        mark = f"[각주 {self._note_count}]"
        out.parts.append(mark)
        out.later.append(lambda: [Block(f"{mark} {flat(self._container(el))}")])
