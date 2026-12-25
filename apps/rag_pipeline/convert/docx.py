"""Word(.docx) → 문단과 표. 읽는 규칙은 `Final_Project_local/tools/document_extraction` 의 추출 도구에서 넓힘."""
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from xml.etree.ElementTree import Element

from rag_pipeline.convert import places
from rag_pipeline.convert.blocks import IMAGE, Block, Cell, Inline
from rag_pipeline.convert.docx_styles import Numbering, Styles, switched_on, value
from rag_pipeline.convert.errors import ConvertError, Notices
from rag_pipeline.convert.ledger import Ledger
from rag_pipeline.convert.package import Package
from rag_pipeline.convert.tables import table
from rag_pipeline.convert.xml_read import every, first, whole

_SKIPPED = frozenset({"w:pPr", "w:rPr", "w:sectPr", "w:sdtPr", "w:tblPr", "w:tblGrid", "w:trPr", "w:tcPr", "w:instrText"})
# (글꼴, 글자의 끝 두 자리). 같은 번호가 글꼴마다 다른 기호: A3 은 Symbol 의 `≤`, Wingdings 2 의 `□`
_SYMBOLS = {("symbol", "A3"): "≤", ("symbol", "B3"): "≥", ("symbol", "B1"): "±", ("symbol", "B4"): "×", ("symbol", "B7"): "·",
            ("wingdings", "FE"): "☑", ("wingdings", "FC"): "✓", ("wingdings", "A8"): "□", ("wingdings", "6F"): "□", ("wingdings", "6E"): "■",
            ("wingdings", "6C"): "●", ("wingdings", "E0"): "→", ("wingdings 2", "52"): "☑", ("wingdings 2", "A3"): "□"}
_SYMBOL_CODE = re.compile(r"(?:F0|00)?([0-9A-F]{2})", re.I)
UNKNOWN_SYMBOL = "[기호]"


@dataclass
class _Inline(Inline):
    paragraph: Element | None = None


def read_docx(package: Package, notices: Notices) -> tuple[Iterator[Block], Ledger]:
    reader = _Docx(package, notices)
    return reader.blocks(), reader.ledger


class _Docx:
    def __init__(self, package: Package, notices: Notices):
        self._package, self._notices = package, notices
        self.ledger = Ledger(places.docx_places, notices)
        self._styles = Styles(package)
        self._numbering = Numbering(package, notices)
        self._notes: dict[tuple[str, str], Element] = {}
        self._note_count = 0
        self._inline_rules: dict[str, Callable[[Element, _Inline], None]] = {
            "w:t": self._text, "m:t": self._text, "a:t": self._text,
            "w:tab": _adds("\t"), "w:ptab": _adds("\t"), "w:cr": _adds("\n"), "a:br": _adds("\n"),
            "w:br": lambda el, out: out.parts.append("\n" if el.get("w:type") in (None, "textWrapping") else " "),
            "w:noBreakHyphen": self._hyphen, "w:sym": self._symbol, "w:r": self._run, "w:ruby": self._ruby,
            "w:sdt": self._control, "w:checkBox": self._check_box, "w:ddList": self._choice_list,
            "mc:AlternateContent": self._alternate, "m:oMath": self._formula, "m:f": self._fraction, "v:textpath": self._word_art,
            "w:txbxContent": lambda el, out: out.later.append(lambda: self._container(el)),
            "w:footnoteReference": lambda el, out: self._note("footnote", el, out),
            "w:endnoteReference": lambda el, out: self._note("endnote", el, out),
            "pic:pic": self._object("IMAGE"), "v:imagedata": self._object("IMAGE"), "c:chart": self._object("CHART"), "cx:chart": self._object("CHART"),
            "dgm:relIds": self._object("SMARTART"), "w:object": self._object("EMBEDDED"), "w:subDoc": self._object("EMBEDDED"),
        }

    def blocks(self) -> Iterator[Block]:
        for kind in ("footnote", "endnote"):
            self._read_notes(kind)
        for unit in self._package.elements("word/document.xml", 3):
            self._open(unit)
            yield from self._block(unit)
            self.ledger.close()
        for note in self._notes.values():
            self.ledger.open(note)
            self.ledger.drop(note, "UNUSED_NOTE")
        self.ledger.other_parts(self._package, places.others(self._package.names, places.DOCX_PARTS, places.DOCX_READ), places.DOCX_LEFT_OUT)

    def _open(self, unit: Element) -> None:
        if places.tracked(unit, places.DOCX_TRACKED):
            raise ConvertError("TRACKED_CHANGES")
        self.ledger.open(unit)

    def _read_notes(self, kind: str) -> None:
        for note in self._package.optional(f"word/{kind}s.xml", 2):
            if places.tracked(note, places.DOCX_TRACKED):
                raise ConvertError("TRACKED_CHANGES")
            self._notes[kind, note.get("w:id", "")] = note

    # ---- 문단과 표가 놓이는 자리

    def _container(self, el: Element) -> list[Block]:
        return [block for child in el for block in self._block(child)]

    def _block(self, el: Element) -> list[Block]:
        if el.tag in _SKIPPED:
            return []
        if el.tag == "w:p":
            return self._paragraph(el)
        if el.tag == "w:tbl":
            return self._table(el)
        if el.tag == "w:sdt" and self._drop_placeholder(el):
            return []
        if el.tag == "mc:AlternateContent":
            return self._container(self._chosen(el))
        if el.tag == "w:altChunk":
            self.ledger.drop(el, "EMBEDDED")
            return [Block(IMAGE)]
        if el.tag in self._inline_rules and el.tag != "w:sdt":  # 문단 밖에 바로 놓인 수식
            return self._walk(el, _Inline()).finish()
        return self._container(el)

    def _paragraph(self, el: Element) -> list[Block]:
        out = _Inline(paragraph=el)
        for child in el:
            self._walk(child, out)
        number = self._styles.number_of(el)
        label = self._numbering.label(*number) if number else ""
        return out.finish(label, self._styles.is_toc(el))

    def _table(self, el: Element) -> list[Block]:
        cells: list[Cell] = []
        merged: dict[int, int | None] = {}  # 세로로 합쳐 가는 칸: 열 → cells 의 자리
        for row, column, tc in _placed(el):
            merge = first(tc, "w:tcPr/w:vMerge")
            goes_on = merge is not None and merge.get("w:val") != "restart"
            if goes_on and (top := merged.get(column)) is not None:
                cells[top] = replace(cells[top], rows=row - cells[top].row + 1)
                self.ledger.drop(tc, "HIDDEN")  # 이어진 칸에 남은 글은 화면에 보이지 않음
            else:
                merged[column] = None if merge is None else len(cells)
                cells.append(Cell(row, column, 1, _span(tc), self._container(tc)))
        return table(cells)

    # ---- 문단 안

    def _walk(self, el: Element, out: _Inline) -> _Inline:
        if rule := self._inline_rules.get(el.tag):
            rule(el, out)
        elif el.tag not in _SKIPPED:
            for child in el:
                self._walk(child, out)
        return out

    def _text(self, el: Element, out: _Inline) -> None:
        self.ledger.use(el)
        out.parts.append(el.text or "")

    def _hyphen(self, el: Element, out: _Inline) -> None:
        self.ledger.use(el)
        out.parts.append("-")

    def _run(self, el: Element, out: _Inline) -> None:
        if self._styles.hidden(el, out.paragraph):
            self.ledger.drop(el, "HIDDEN")
            return
        for child in el:
            self._walk(child, out)

    def _symbol(self, el: Element, out: _Inline) -> None:
        self.ledger.drop(el, "SYMBOL")
        code = _SYMBOL_CODE.fullmatch(el.get("w:char", ""))
        out.parts.append(_SYMBOLS.get((el.get("w:font", "").lower(), code[1].upper()), UNKNOWN_SYMBOL) if code else UNKNOWN_SYMBOL)

    def _word_art(self, el: Element, out: _Inline) -> None:
        self.ledger.use(el)
        self._notices.add("WORD_ART")
        out.parts.append(el.get("string", ""))

    def _ruby(self, el: Element, out: _Inline) -> None:
        self._notices.add("RUBY")
        for name, wrap in (("w:rubyBase", ""), ("w:rt", "()")):
            out.parts.append(wrap[:1])
            for part in every(el, name):
                self._walk(part, out)
            out.parts.append(wrap[1:])

    def _formula(self, el: Element, out: _Inline) -> None:
        self._notices.add("FORMULA")
        for child in el:
            self._walk(child, out)

    def _fraction(self, el: Element, out: _Inline) -> None:
        for name, after in (("m:num", ")/("), ("m:den", ")")):
            out.parts.append("(" if name == "m:num" else "")
            for part in every(el, name):
                self._walk(part, out)
            out.parts.append(after)

    def _object(self, reason: str) -> Callable[[Element, _Inline], None]:
        def left_out(el: Element, out: _Inline) -> None:
            if self.ledger.drop(el, reason):
                out.parts.append(IMAGE)
        return left_out

    def _control(self, el: Element, out: _Inline) -> None:
        if not self._drop_placeholder(el):
            for child in el:
                self._walk(child, out)

    def _drop_placeholder(self, el: Element) -> bool:
        """양식 칸에 아무것도 쓰지 않아 안내 글이 보이는 상태."""
        if not switched_on(el, "w:sdtPr/w:showingPlcHdr"):
            return False
        self.ledger.drop(el, "PLACEHOLDER")
        return True

    def _check_box(self, el: Element, out: _Inline) -> None:
        self.ledger.use(el)
        checked = switched_on(el, "w:checked")
        out.parts.append("☑" if (switched_on(el, "w:default") if checked is None else checked) else "☐")

    def _choice_list(self, el: Element, out: _Inline) -> None:
        self.ledger.use(el)
        entries = [entry.get("w:val", "") for entry in every(el, "w:listEntry")]
        picked = whole(value(el, "w:result") or value(el, "w:default"))
        out.parts.append(entries[picked] if 0 <= picked < len(entries) else "")

    def _alternate(self, el: Element, out: _Inline) -> None:
        for child in self._chosen(el):
            self._walk(child, out)

    def _chosen(self, el: Element) -> Element:
        """같은 내용을 두 벌 둔 자리: 글이나 그림이 있는 첫째 것만 쓰고 나머지는 뺌."""
        chosen = next((child for child in el if any(places.docx_places(child))), el[0] if len(el) else el)
        for child in el:
            if child is not chosen:
                self.ledger.drop(child, None)
        return chosen

    def _note(self, kind: str, el: Element, out: _Inline) -> None:
        note = self._notes.pop((kind, el.get("w:id", "")), None)
        if note is None:
            return
        self._note_count += 1
        mark = f"[각주 {self._note_count}]"
        out.parts.append(mark)

        def written() -> list[Block]:
            self.ledger.open(note)
            blocks = self._container(note)
            return [Block(f"{mark} {blocks[0].text}"), *blocks[1:]] if blocks and blocks[0].rows is None else blocks
        out.later.append(written)


def _adds(text: str) -> Callable[[Element, _Inline], None]:
    return lambda el, out: out.parts.append(text)


def _inside(el: Element, tag: str) -> Iterator[Element]:
    """양식 칸으로 싸인 줄 · 칸까지. 겹친 표 안으로는 들어가지 않음."""
    for child in el:
        if child.tag == tag:
            yield child
        elif child.tag in ("w:sdt", "w:sdtContent", "w:customXml"):
            yield from _inside(child, tag)


def _placed(el: Element) -> Iterator[tuple[int, int, Element]]:
    """(줄, 열, 칸). 옆으로 합친 칸은 그만큼 열을 건너뜀."""
    for row, tr in enumerate(_inside(el, "w:tr")):
        column = whole(value(tr, "w:trPr/w:gridBefore"))
        for tc in _inside(tr, "w:tc"):
            yield row, column, tc
            column += _span(tc)


def _span(tc: Element) -> int:
    return max(1, whole(value(tc, "w:tcPr/w:gridSpan"), 1))
