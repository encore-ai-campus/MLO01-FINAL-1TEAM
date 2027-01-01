"""문서에서 걸린 개인정보의 자리(경계 계약 5.5). 하나라도 있으면 글을 바꾸지 않고 검수로 보냄: 두어도 되는지는 사람이 정함.

자리는 판의 `raw_markdown`(머리말 포함)의 글자 자리로 `document_pii_finding` 에 한 건 한 줄. 값은 표에도 로그에도 적지 않음.
검수 화면이 읽고(`rag_api/documents/admin/findings.py`), 반려하면 DB 트리거가 그 자리를 가림(증분 20261231_12).
"""
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from rag_pipeline.convert.errors import Notices
from rag_shared.cleanse import NUMBERS, Bars, Finding, _cleanse, find_pii, labelled
from rag_shared.person_names import Staff, people
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.salary import SALARY_NOTICES, Pay, pay_scores
from rag_shared.source_header import HEADER_TEXT_KEYS
from rag_shared.version_header import body_of, header_or_empty

RULE = "rule"  # 찾은 쪽
INSERT_SQL = """
INSERT INTO document_pii_finding (version_id, kind, start_at, end_at, found_by, score) VALUES ($1, $2, $3, $4, $5, $6::float8)
"""
STAFF_SQL = "SELECT name, employee_no FROM user_account"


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
        placed: dict[tuple[int, int, str], Finding] = {}
        for one in self.body:
            _keep(placed, one._replace(start=one.start + at, end=one.end + at))
        kept = header_or_empty(raw) if self.header else {}
        for key, one in self.header:
            if kept.get(key):
                _keep(placed, _in_line(raw, key, one, _said(kept[key])))
        return sorted(placed.values(), key=lambda one: one[1:])


def _keep(placed: dict[tuple[int, int, str], Finding], one: Finding) -> None:
    key = (one.start, one.end, one.kind)
    prev = placed.get(key)
    if prev is None or one.score > prev.score:
        placed[key] = one


def _said(value: Any) -> str:
    """머리말 칸의 글. 목록은 이어서."""
    return " ".join(map(str, value)) if isinstance(value, list) else str(value or "")


def _unquoted(raw: str, start: int, end: int) -> tuple[int, int]:
    same = end - start > 2 and raw[start] == raw[end - 1]
    return (start + 1, end - 1) if same and raw[start] in ("'", '"') else (start, end)


def _in_line(raw: str, key: str, one: Finding, said: str) -> Finding:
    name = f"\n{key}: "
    line = raw.index(name) + len(name)
    line_end, words = raw.index("\n", line), said[one.start:one.end]
    start = raw.find(words, line + one.start, line_end)
    if start >= 0:
        return one._replace(start=start, end=start + len(words))
    lo, hi = _unquoted(raw, line, line_end)
    return one._replace(start=lo, end=hi)


async def staff_of(conn) -> Staff:
    """직원 명부. 막힌 계정도: 지난 문서에 이름이 있음. 문서에서만 쓰고, 이름과 사번은 자리 표 · 로그 · 오류 어디에도 넣지 않음."""
    return Staff(await conn.fetch(STAFF_SQL))


def look(head: Mapping[str, Any], body: str, policy: InputPiiPolicy, staff: Staff | None = None) -> DocumentPii:
    """`head` 는 머리말, `body` 는 저장할 글(정제하고 형식 문자를 뺀 것)."""
    bars = Bars(policy.person_titles, policy.document_score)
    said = {key: _said(head.get(key)) for key in HEADER_TEXT_KEYS}
    in_header = [(key, one) for key, text in said.items() for one in find_pii(text, bars, NUMBERS)]
    in_body = find_pii(body, bars, NUMBERS)
    texts = {key: _Hidden(text, [one for name, one in in_header if name == key]) for key, text in said.items()}
    who, hidden = people(policy.person_titles), _Hidden(body, in_body)
    in_title, pay = pay_scores(texts["title"].text, hidden.text, who, staff)
    in_header += [("title", one) for one in texts["title"].pay(in_title, policy)]
    in_header += [(key, one) for key, text in texts.items() if key != "title" for one in text.pay(pay_scores("", text.text, who, staff)[1], policy)]
    in_body += hidden.pay(pay, policy)
    return DocumentPii(tuple(in_header), tuple(sorted(in_body, key=lambda one: one[1:])), _warnings([*(one for _, one in in_header), *in_body], policy))


class _Hidden:
    """찾은 번호를 이름표로 바꾼 글: 번호의 숫자가 금액으로 읽히지 않게."""

    def __init__(self, text: str, found: Iterable[Finding]) -> None:
        self._places = list(range(len(text)))
        masked = labelled(text, found, self._places)
        if not masked.isascii() and any(unicodedata.category(ch) == "Cf" for ch in set(masked)):
            kept = [(ch, pos) for ch, pos in zip(masked, self._places) if unicodedata.category(ch) != "Cf"]
            self._places = [pos for _, pos in kept]
            masked = "".join(ch for ch, _ in kept)
        self.text = _cleanse(masked, self._places)

    def pay(self, amounts: Iterable[Pay], policy: InputPiiPolicy) -> list[Finding]:
        return [Finding("salary", self._places[one.start], self._places[one.end - 1] + 1, one.score) for one in amounts if one.score >= policy.salary_check_score]


def _warnings(found: Iterable[Finding], policy: InputPiiPolicy) -> tuple[str, ...]:
    """종류마다 찾은 수. 급여는 둘로 나눔: 특정 사람의 것과, 사람이 확인할 것."""
    counts = Counter(SALARY_NOTICES[one.score < policy.salary_person_score] if one.kind == "salary" else one.kind for one in found)
    pay = [(name, counts.pop(name, 0)) for name in SALARY_NOTICES]
    notices = Notices()
    for kind, count in counts.items():
        notices.add(f"PII_{kind.upper()}", count)
    return (*notices.codes(), *(f"WARN:{name}:{count}" for name, count in pay if count))


async def save(conn, version_id: UUID, raw: str, found: DocumentPii) -> None:
    if found.needs_review:
        await conn.executemany(INSERT_SQL, [(version_id, one.kind, one.start, one.end, RULE, one.score) for one in found.in_raw(raw)])


def look_again(raw: str, policy: InputPiiPolicy, staff: Staff | None = None) -> DocumentPii:
    """저장된 판의 글에서 다시."""
    return look(header_or_empty(raw), body_of(raw), policy, staff)
