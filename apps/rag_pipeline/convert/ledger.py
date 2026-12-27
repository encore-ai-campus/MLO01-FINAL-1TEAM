"""글이 조용히 빠지지 않았는지: 글 조각마다 "썼다" 또는 "까닭을 적고 뺐다"를 표시하고, 쓴 조각이 바뀐 글에 차례대로 있는지 봄.

무엇이 글 조각인지는 변환기가 아니라 `places.py` 가 정합니다. 변환기가 모르는 자리는 표시가 없어 `TEXT_LOST` 가 됩니다.
"""
import re
from collections.abc import Callable, Iterable
from xml.etree.ElementTree import Element

from rag_pipeline.convert.blocks import plain
from rag_pipeline.convert.errors import ConvertError, Notices
from rag_pipeline.convert.package import Package
from rag_pipeline.convert.places import LeftOut

_IGNORED = re.compile(r"[\s()\[\]【】（）〔〕〈〉＜＞<>|\\#]+")  # 제목의 괄호 모양 · 빈칸 · Markdown 기호는 바꿔 쓰는 것이라 견주지 않음


class Ledger:
    def __init__(self, places: Callable[[Element], Iterable[tuple[Element, str]]], notices: Notices):
        self._places, self._notices = places, notices
        self._open: dict[Element, str] = {}
        self._used: list[str] = []

    def open(self, unit: Element) -> None:
        """`unit` 안의 글 조각을 모두 적음. 글이 빈 조각은 표시만 확인하고 견주지는 않음(그림 · 기호)."""
        self._open.update(self._places(unit))

    def use(self, el: Element) -> None:
        if text := self._open.pop(el, None):
            self._used.append(text)

    def drop(self, tree: Element, reason: str | None) -> bool:
        """`tree` 안의 조각을 모두 빼고, 뺀 것이 있으면 `reason` 을 하나 알림. None 은 같은 글이 한 벌 더 있는 자리."""
        gone = self._take(tree)
        if gone and reason:
            self._notices.leave_out(reason, gone)
        return bool(gone)

    def _take(self, tree: Element) -> list[str]:
        return [text for el in tree.iter() if (text := self._open.pop(el, None)) is not None]

    def leave(self, el: Element, reason: str) -> None:
        """`el` 하나만 뺌. 안쪽(그림 제목)은 따로 표시함."""
        if (text := self._open.pop(el, None)) is not None:
            self._notices.leave_out(reason, [text])

    def other_parts(self, package: Package, names: Iterable[str], left_out: LeftOut) -> None:
        """본문이 아닌 부분들. 싣지 않기로 한 것은 종류를 알리고, 목록에 없는 부분에 글이 있으면 표시가 남아 실패."""
        for name in names:
            reasons = [reason for pattern, reason in left_out if pattern.fullmatch(name)]
            found = [text for unit in package.elements(name, 2) for text in self._skipped(unit, bool(reasons))]
            if found and reasons[0]:
                self._notices.leave_out(reasons[0], found)
        self.close()

    def _skipped(self, unit: Element, is_known: bool) -> list[str]:
        """본문이 아닌 부분의 한 덩어리에서 뺀 글. 모르는 부분이면 표시를 남겨 둠."""
        self.open(unit)
        return self._take(unit) if is_known else []

    def close(self) -> None:
        """연 조각이 모두 표시됐는지."""
        if self._open:
            raise ConvertError("TEXT_LOST")

    def check(self, everything: str) -> None:
        """쓴 조각이 `everything` 에 차례대로 있는지. 만들어 넣은 번호 · 되풀이한 칸은 더해진 글이라 괜찮음."""
        written, at = _IGNORED.sub("", everything), 0
        for text in self._used:
            wanted = _IGNORED.sub("", plain(text))
            found = written.find(wanted, at)
            if found < 0:
                raise ConvertError("TEXT_LOST")
            at = found + len(wanted)
