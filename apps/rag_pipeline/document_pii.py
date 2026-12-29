"""문서에서 걸린 개인정보의 자리(경계 계약 5.5). 하나라도 있으면 글을 바꾸지 않고 검수로 보냄: 두어도 되는지는 사람이 정함.

자리는 판의 `raw_markdown`(머리말 포함)의 글자 자리로 `document_pii_finding` 에 한 건 한 줄. 값은 표에도 로그에도 적지 않음.
검수 화면이 읽고(`rag_api/documents/admin/findings.py`), 반려하면 DB 트리거가 그 자리를 가림(증분 20261231_12).
"""
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from rag_pipeline.convert.errors import Notices
from rag_shared.cleanse import Finding, find_pii, labelled
from rag_shared.salary import SALARY_NOTICES
from rag_shared.salary_left import pay_left
from rag_shared.source_header import HEADER_TEXT_KEYS
from rag_shared.version_header import body_of, header_or_empty

RULE = "rule"  # 찾은 쪽
INSERT_SQL = """
INSERT INTO document_pii_finding (version_id, kind, start_at, end_at, found_by) VALUES ($1, $2, $3, $4, $5)
"""


@dataclass(frozen=True)
class DocumentPii:
    """머리말의 글 칸과 본문에서 걸린 것. 자리는 각각 그 칸의 글과 본문의 것."""
    header: tuple[tuple[str, Finding], ...] = ()  # (칸, 걸린 자리)
    body: tuple[Finding, ...] = ()
    warnings: tuple[str, ...] = ()  # 판에 남길 종류와 개수

    @property
    def needs_review(self) -> bool:
        return bool(self.header or self.body)

    def in_raw(self, raw: str) -> list[Finding]:
        """`raw_markdown` 의 자리로. 머리말의 것은 그 칸의 줄에서 찾고, 머리말이 글자를 달리 적었으면(`\\_`, 목록의 쉼표) 그 줄 전체.
        판의 머리말에 남지 않은 칸(너무 긴 용어 목록)은 자리가 없음."""
        at = len(raw) - len(body_of(raw))
        placed = {one._replace(start=one.start + at, end=one.end + at) for one in self.body}
        kept = header_or_empty(raw) if self.header else {}
        placed.update(_in_line(raw, key, one, _said(kept[key])) for key, one in self.header if kept.get(key))
        return sorted(placed, key=lambda one: one[1:])


def _said(value: Any) -> str:
    """머리말 칸의 글. 목록은 이어서."""
    return " ".join(map(str, value)) if isinstance(value, list) else str(value or "")


def _in_line(raw: str, key: str, one: Finding, said: str) -> Finding:
    name = f"\n{key}: "
    line = raw.index(name) + len(name)
    line_end, words = raw.index("\n", line), said[one.start:one.end]
    start = raw.find(words, line + one.start, line_end)
    return one._replace(start=start, end=start + len(words)) if start >= 0 else one._replace(start=line, end=line_end)


def look(head: Mapping[str, Any], body: str, titles: tuple[str, ...]) -> DocumentPii:
    """`head` 는 머리말, `body` 는 저장할 글(정제하고 형식 문자를 뺀 것). `titles` 는 회사가 더한 직함(설정 `input_pii_policy.person_titles`)."""
    in_header = [(key, one) for key in HEADER_TEXT_KEYS for one in find_pii(_said(head.get(key)), titles)]
    title, title_at = _said(head.get("title")), list(range(len(_said(head.get("title")))))
    sure = find_pii(body, titles)
    offsets = list(range(len(body)))
    left = pay_left(labelled(title, [one for key, one in in_header if key == "title"], title_at), labelled(body, sure, offsets), titles)
    unsure = [Finding("salary", offsets[start], offsets[end - 1] + 1) for section in left.sections for start, end in section]
    in_title = [("title", Finding("salary", title_at[start], title_at[end - 1] + 1)) for start, end in left.title]
    warnings = _warnings([*(one for _, one in in_header), *sure], left.count)
    return DocumentPii((*in_header, *in_title), tuple(sorted((*sure, *unsure), key=lambda one: one[1:])), warnings)


def _warnings(sure: Iterable[Finding], sections: int) -> tuple[str, ...]:
    """종류마다 찾은 수. 급여는 둘로 나눔: 특정 사람의 것으로 찾은 자리의 수와, 누구의 것인지 모르는 급여가 있는 절의 수."""
    found = Counter(one.kind for one in sure)
    pay = zip(SALARY_NOTICES, (found.pop("salary", 0), sections))
    notices = Notices()
    for kind, count in found.items():
        notices.add(f"PII_{kind.upper()}", count)
    return (*notices.codes(), *(f"WARN:{name}:{count}" for name, count in pay if count))


async def save(conn, version_id: UUID, raw: str, found: DocumentPii) -> None:
    if found.needs_review:
        await conn.executemany(INSERT_SQL, [(version_id, one.kind, one.start, one.end, RULE) for one in found.in_raw(raw)])


def look_again(raw: str, titles: tuple[str, ...]) -> DocumentPii:
    """저장된 판의 글에서 다시."""
    return look(header_or_empty(raw), body_of(raw), titles)
