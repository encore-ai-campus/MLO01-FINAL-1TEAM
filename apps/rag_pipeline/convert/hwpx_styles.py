"""한글(HWPX)의 문단 번호 · 개요 번호 · 글머리표: `Contents/header.xml` 의 정의로 번호를 계산함."""
import re
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

from rag_pipeline.convert.errors import Notices
from rag_pipeline.convert.numbers import Counter, shape
from rag_pipeline.convert.package import Package
from rag_pipeline.convert.xml_read import every, whole


@dataclass
class _Numbering:
    heads: dict[int, Element]
    counter: Counter = field(default_factory=lambda: Counter(first=1))


class Numbering:
    def __init__(self, package: Package, notices: Notices):
        self._notices = notices
        self._headings: dict[str, Element] = {}
        self._numberings: dict[str, _Numbering] = {}
        self.outline = "1"  # 구역이 정한 개요 번호 모양
        for el in package.optional("Contents/header.xml", 4):
            if el.tag == "hh:paraPr" and (heading := next(el.iter("hh:heading"), None)) is not None:
                self._headings[el.get("id", "")] = heading
            elif el.tag == "hh:numbering":
                self._numberings[el.get("id", "")] = _Numbering({whole(head.get("level")): head for head in every(el, "hh:paraHead")})

    def label(self, paragraph: Element) -> str:
        """이 문단 앞에 붙는 번호. 부를 때마다 하나씩 셈."""
        heading = self._headings.get(paragraph.get("paraPrIDRef", ""))
        kind = heading.get("type", "NONE") if heading is not None else "NONE"
        if kind == "BULLET":
            return "- "
        if kind not in ("NUMBER", "OUTLINE"):
            return ""
        numbering = self._numberings.get(self.outline if kind == "OUTLINE" else heading.get("idRef", ""))
        level = whole(heading.get("level")) + 1  # 문단은 0부터, 번호 정의는 1부터 셈
        if numbering is None or level not in numbering.heads:
            return ""
        numbering.counter.next(level, lambda k: self._start(numbering, k))
        text = re.sub(r"\^(\d{1,2})", lambda found: self._shown(numbering, int(found[1])), numbering.heads[level].text or "")
        text = re.sub(r"\^([nN])", lambda found: self._path(numbering, level, "." if found[1] == "N" else ""), text)
        return f"{text} " if text.strip() else ""

    @staticmethod
    def _start(numbering: _Numbering, level: int) -> int:
        head = numbering.heads.get(level)
        return whole(head.get("start"), 1) if head is not None else 1

    def _path(self, numbering: _Numbering, level: int, end: str) -> str:
        """첫 수준부터의 번호를 점으로 이음: 1.2.3. 실물에서 보지 못한 꼴이라 알림도 남김."""
        self._notices.add("NUMBER_SHAPE")
        return ".".join(self._shown(numbering, k) for k in range(1, level + 1)) + end

    def _shown(self, numbering: _Numbering, level: int) -> str:
        head, count = numbering.heads.get(level), numbering.counter.counts.get(level, 1)
        text = shape(count, head.get("numFormat", "DIGIT") if head is not None else "DIGIT")
        if text is None:
            self._notices.add("NUMBER_SHAPE")
        return text if text is not None else str(count)
