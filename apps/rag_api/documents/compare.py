"""두 글의 줄 비교(관리자의 검수 변경점이 같이 씀)와 지난 판 비교표(documents_view.md, 시나리오 v2.0 129 · 339줄)."""
import asyncio
import re
from difflib import SequenceMatcher
from itertools import accumulate, groupby
from os.path import commonprefix
from typing import NamedTuple

from rag_api.contracts.common import ApiError
from rag_api.contracts.documents import ComparedVersion, DiffHunk, DocumentComparison
from rag_api.documents.service import Opened, Visit, badge_of, find_version, not_found, shown_level, version_item
from rag_shared.sql import render
from rag_shared.version_header import body_of

# 두 판의 본문을 한 시점에. 판 목록을 읽은 뒤 현행이 바뀌었으면 행이 없음(문서 문을 다시 걸고, 열 수 있다고 본 두 판 그대로만)
BODIES_SQL = """
SELECT lv.raw_markdown AS base, v.raw_markdown AS target
FROM document d JOIN document_version v ON v.version_id = d.current_version_id
                 JOIN document_version lv ON lv.doc_id = d.doc_id AND lv.version_id = {base_id} AND lv.version_status = 'archived'
WHERE {where} AND d.doc_id = {doc_id} AND v.version_id = {target_id}
"""
MAX_STEPS = 10_000_000  # 기술 값: 줄을 맞춰 보는 횟수의 상한. 넘으면 앞뒤로 같은 줄만 덜어 내고 가운데는 한 덩어리로

# 한 줄과 바로 뒤의 빈 줄들을 한 단위로: 빈 줄을 따로 견주면 문서의 절반이 같은 줄이라 전면 개정된 5,000줄에 몇 분이 걸림
_UNITS = re.compile(r"[^\n]*\n(?:[^\S\n]*\n)*|[^\n]+")


class TooManySteps(Exception):
    """줄이 되풀이되는 긴 글이라 맞춤에 몇 초 넘게 걸림."""


class _Matcher(SequenceMatcher):
    """맞춰 본 횟수를 세다가 상한에서 멈춤: 걸리는 시간은 줄 수가 아니라 같은 줄이 되풀이되는 모양이 정해, 하기 전에는 모름."""
    def __init__(self, a: list[str], b: list[str]):
        # autojunk: 같은 표 줄이 되풀이되는 긴 문서에서 그 줄은 맞춤의 기준으로 삼지 않음(기준이 되면 줄 수의 세제곱까지 걸림)
        super().__init__(a=a, b=b, autojunk=True)
        self.upto = list(accumulate((1 + len(self.b2j.get(unit, ())) for unit in a), initial=0))
        self.left = MAX_STEPS

    def find_longest_match(self, alo=0, ahi=None, blo=0, bhi=None):
        self.left -= self.upto[len(self.a) if ahi is None else ahi] - self.upto[alo]
        if self.left < 0:
            raise TooManySteps
        return super().find_longest_match(alo, ahi, blo, bhi)


class Diff(NamedTuple):
    hunks: list[DiffHunk]
    is_coarse: bool  # 줄 단위로 견주지 못하고 바뀐 자리 전체를 한 덩어리로 냄


def _changed(old: str, new: str) -> list[tuple[str, str]]:
    """바뀐 덩어리에서 앞뒤로 같은 줄은 덜어 냄(빈 줄만 다른 줄이 지웠다 더한 것으로 보이지 않게)."""
    a, b = old.splitlines(keepends=True), new.splitlines(keepends=True)
    head = commonprefix([a, b])
    a, b = a[len(head):], b[len(head):]
    tail = commonprefix([a[::-1], b[::-1]])[::-1]
    return [("equal", "".join(head)), ("delete", "".join(a[:len(a) - len(tail)])),
            ("insert", "".join(b[:len(b) - len(tail)])), ("equal", "".join(tail))]


def _parts(base: str, target: str) -> list[tuple[str, str]]:
    a, b = _UNITS.findall(base), _UNITS.findall(target)
    parts: list[tuple[str, str]] = []
    for tag, i1, i2, j1, j2 in _Matcher(a, b).get_opcodes():
        old, new = "".join(a[i1:i2]), "".join(b[j1:j2])
        parts += [("equal", old)] if tag == "equal" else _changed(old, new)
    return parts


def diff_markdown(base_body: str | None, target_body: str) -> Diff:
    """줄 단위 변경점(documents_admin.md 3.3). 견줄 글이 없으면 insert 한 덩어리."""
    if base_body is None:
        return Diff([DiffHunk(op="insert", text=target_body)], False)
    is_coarse = False
    try:
        parts = _parts(base_body, target_body)
    except TooManySteps:
        parts, is_coarse = _changed(base_body, target_body), True
    grouped = groupby((part for part in parts if part[1]), key=lambda part: part[0])
    return Diff([DiffHunk(op=op, text="".join(text for _, text in same)) for op, same in grouped], is_coarse)


async def compare(visit: Visit, doc_id: str, doc_version: str) -> DocumentComparison:
    """지난 판과 지금 현행 판. 여는 권한 · 막힌 답 · 거부 감사는 원문 보기와 같음(`find_version`)."""
    found = await find_version(visit, doc_id, doc_version)
    old, current = found.wanted, next(row for row in found.openable if row["is_current"])
    if old["is_current"]:
        raise ApiError(422, "VALIDATION_FAILED", "doc_version: 지금 현행인 판입니다. 견줄 지난 판을 고르세요.")
    sql, args = render(BODIES_SQL, where=found.where, doc_id=doc_id, base_id=old["version_id"], target_id=current["version_id"])
    row = await visit.pool.fetchrow(sql, *args)
    if row is None:
        raise not_found()
    diff = await asyncio.to_thread(diff_markdown, body_of(row["base"]), body_of(row["target"]))

    # 한 번 본 일이라 한 줄. 등급은 둘 가운데 엄한 쪽
    opened = Opened(doc_id, old["dept_owner"], old["version_id"], old["doc_version"], min(shown_level(old), shown_level(current)), "compare")
    visit.audit("doc_view", opened.detail(visit.who.ctx, visit.trace_id, compared_with=current["doc_version"]))
    return DocumentComparison(doc_id=doc_id, title=current["title"], base=_compared(old, visit), target=_compared(current, visit),
                              hunks=diff.hunks, is_coarse=diff.is_coarse, trace_id=visit.trace_id)


def _compared(row, visit: Visit) -> ComparedVersion:
    return ComparedVersion(**version_item(row).model_dump(), version_badge=badge_of(row, visit))
