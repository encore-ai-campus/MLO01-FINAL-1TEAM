"""두 글의 줄 비교. 관리자의 검수 변경점과 지난 판 비교표가 같이 씀."""
import re
from difflib import SequenceMatcher
from itertools import groupby
from os.path import commonprefix

from rag_api.contracts.documents import DiffHunk

# 한 줄과 바로 뒤의 빈 줄들을 한 단위로: 빈 줄을 따로 견주면 문서의 절반이 같은 줄이라 전면 개정된 5,000줄에 몇 분이 걸림
_UNITS = re.compile(r"[^\n]*\n(?:[^\S\n]*\n)*|[^\n]+")


def _changed(old: str, new: str) -> list[tuple[str, str]]:
    """바뀐 덩어리에서 앞뒤로 같은 줄은 덜어 냄(빈 줄만 다른 줄이 지웠다 더한 것으로 보이지 않게)."""
    a, b = old.splitlines(keepends=True), new.splitlines(keepends=True)
    head = commonprefix([a, b])
    a, b = a[len(head):], b[len(head):]
    tail = commonprefix([a[::-1], b[::-1]])[::-1]
    return [("equal", "".join(head)), ("delete", "".join(a[:len(a) - len(tail)])),
            ("insert", "".join(b[:len(b) - len(tail)])), ("equal", "".join(tail))]


def diff_markdown(base_body: str | None, target_body: str) -> list[DiffHunk]:
    """줄 단위 변경점(documents_admin.md 3.3). 견줄 글이 없으면 insert 한 덩어리."""
    if base_body is None:
        return [DiffHunk(op="insert", text=target_body)]
    a, b = _UNITS.findall(base_body), _UNITS.findall(target_body)
    parts: list[tuple[str, str]] = []
    # autojunk: 같은 표 줄이 되풀이되는 긴 문서에서 그 줄은 맞춤의 기준으로 삼지 않음(기준이 되면 줄 수의 세제곱까지 걸림)
    for tag, i1, i2, j1, j2 in SequenceMatcher(a=a, b=b, autojunk=True).get_opcodes():
        old, new = "".join(a[i1:i2]), "".join(b[j1:j2])
        parts += [("equal", old)] if tag == "equal" else _changed(old, new)
    grouped = groupby((part for part in parts if part[1]), key=lambda part: part[0])
    return [DiffHunk(op=op, text="".join(text for _, text in same)) for op, same in grouped]
