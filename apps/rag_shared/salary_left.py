"""확실한 것(`salary.py`)을 빼고도 급여로 보이는 금액이 남았는지. 하나라도 있으면 사람이 본 뒤에 게시함.

특정 사람의 급여는 글의 모양으로 다 찾을 수 없어 여기서는 넓고 단순하게 봄. 둘 가운데 하나면 듦.
- 급여 낱말과 금액이 한 절(위 제목과 문서 제목까지)에 있음. 누구의 것인지 묻지 않아 직급별 기준표도 듦.
  표와 짧은 줄의 금액은 모두, 긴 글은 낱말이 같은 문장이나 바로 앞뒤 문장에 있을 때.
- 틀림없는 사람의 이름과 분명한 금액이 한 문서(제목까지)에 있음. 급여 낱말이 없어도 됨.
"""
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from operator import and_, or_
from typing import NamedTuple

from rag_shared.person_names import People, people
from rag_shared.salary_table import is_person_label
from rag_shared.salary_words import UNITS, WIDE_PAY, amount_spans, closed_up, has_amount, has_money, sentences

_IN_UNITS = re.compile(rf"단위\s*+[:：]?\s*+[{UNITS}]*+\s*+원")  # `단위: 백만원` 이면 두 자리 수도 금액
_TWO_DIGITS = re.compile(r"(?<!\d)\d{2,}(?!\d)")
_CELL_END = re.compile(r"[|\t]|</t[dhr]>")
_SHORT = 50  # 이보다 짧은 줄이나 칸은 글이 아니라 서식의 값
_NEAR = 100  # 이보다 짧은 문장만 앞뒤 문장에 이어 읽고, 직함 없는 이름을 찾음
_HEADING = re.compile(r"(#{1,6})\s(.*)")


@dataclass(frozen=True)
class PayLeft:
    """급여로 보이는 금액이 남은 곳. 자리는 받은 글의 것."""
    title: list[tuple[int, int]]  # 제목의 금액. 금액을 짚지 못했으면 제목 전체
    sections: list[list[tuple[int, int]]]  # 절마다 금액의 자리. 금액을 짚지 못했으면 절에서 글이 있는 첫 줄

    @property
    def count(self) -> int:
        """절의 수. 제목에 금액이 있으면 하나로 셈."""
        return bool(self.title) + len(self.sections)


class _Section(NamedTuple):
    above: list[str]  # 이 절의 제목과 그 위의 제목들
    lines: list[tuple[int, str]]  # (시작하는 자리, 줄). 제목 줄은 뺌
    heading: tuple[int, str] | None  # 제목 줄에서 `#` 를 뗀 것


def pay_left(title: str, masked: str, titles: tuple[str, ...] = ()) -> PayLeft:
    """적힌 대로 읽은 것과 벌어진 글자를 붙여 읽은 것 가운데 하나라도 걸리면 듦: 붙이면 `허준 님 월` 의 이름이 `님월` 에 묻힘."""
    sections = list(_sections(masked))
    readings = [(read(title), [([*map(read, one.above)], [read(line) for _, line in one.lines]) for one in sections]) for read in (str, closed_up)]
    lines = (line for head, read in readings for line in (head, *(line for headings, body in read for line in (*headings[-1:], *body))))
    who = people(titles)
    names_a_person = any(_mentions_a_person(line, who) for line in lines)
    in_title, *shown = map(or_, *(_shown(head, read, names_a_person) for head, read in readings))
    return PayLeft(_places(_Section([], [(0, title)], None)) if in_title else [], [_places(one) for one, is_shown in zip(sections, shown) if is_shown])


def _places(section: _Section) -> list[tuple[int, int]]:
    lines = [*filter(None, [section.heading]), *section.lines]
    return _amounts(lines) or [(at, at + len(line)) for at, line in lines if line.strip()][:1]


def _amounts(lines: Sequence[tuple[int, str]]) -> list[tuple[int, int]]:
    """금액으로 볼 수의 자리. 벌어진 글자(`3 , 4 0 0`)도, `단위: 백만원` 아래의 두 자리 수도."""
    small = any(_IN_UNITS.search(line) for _, line in lines)
    found = set()
    for at, line in lines:
        found.update((at + start, at + end) for start, end in amount_spans(line))
        if small:
            found.update((at + m.start(), at + m.end()) for m in _TWO_DIGITS.finditer(line))
    return _joined(found)


def _joined(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """겹친 것은 하나로, 앞에서부터."""
    joined: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if joined and start < joined[-1][1]:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return joined


def _shown(title: str, sections: Sequence[tuple[list[str], list[str]]], names_a_person: bool) -> Iterator[bool]:
    """제목과 절마다 급여로 보이는 금액이 있는지."""
    is_titled = WIDE_PAY.search(title) is not None
    yield has_amount(title) if is_titled else names_a_person and has_money(title)
    carried = False  # 바로 앞 절이 급여를 말하고 금액 없이 끝남: `연봉 현황` 아래의 `인사팀`
    for headings, lines in sections:
        named = is_titled or any(map(WIDE_PAY.search, headings))
        own = [*headings[-1:], *lines]
        is_a_persons = names_a_person and any(map(has_money, own))
        shown = is_a_persons or _shows_pay(own, named or carried)
        yield shown
        is_intro = not shown and all(len(line) <= _SHORT for line in lines)
        carried = is_intro and any(WIDE_PAY.search(line) and not line.rstrip(" .").endswith("다") for line in (*headings, *lines))


def _sections(text: str) -> Iterator[_Section]:
    above: list[tuple[int, str]] = []
    section, at = _Section([], [], None), 0
    for line in text.split("\n"):
        if m := _HEADING.match(line):
            yield section
            above = [*((level, heading) for level, heading in above if level < len(m[1])), (len(m[1]), m[2])]
            section = _Section([heading for _, heading in above], [], (at + m.start(2), m[2]))
        elif line.strip():
            section.lines.append((at, line))
        at += len(line) + 1
    yield section


def _mentions_a_person(line: str, who: People) -> bool:
    """이름 + 직함 · 님, 이름표(`성명`), 이름만 든 칸. 직함 없는 이름은 짧은 문장에서만: 긴 글에는 이름처럼 읽히는 말(`마진율`)이 많음."""
    cells = [cell.strip(" *") for cell in _CELL_END.split(line)]
    if who.is_about_a_person(line) or any(map(is_person_label, cells)):
        return True
    return any(who.is_clear_name(cell, cell) for cell in cells) or any(who.has_a_bare_name(sentence) for _, sentence in sentences(line) if len(sentence) <= _NEAR)


def _shows_pay(lines: Sequence[str], is_named: bool) -> bool:
    if not is_named and not any(map(WIDE_PAY.search, lines)):
        return False
    pieces = [piece for line in lines for piece in _CELL_END.split(line)]
    if _has_small_amounts(lines) or any(len(piece) <= _SHORT and has_amount(piece) for piece in pieces):
        return True
    return _is_said([sentence for piece in pieces for _, sentence in sentences(piece)], is_named)


def _is_said(said: Sequence[str], is_named: bool) -> bool:
    """금액이 든 문장이나 그 앞뒤 문장에 급여 낱말이 있는지."""
    with_pay = [is_named or WIDE_PAY.search(sentence) is not None for sentence in said]
    with_amount = [has_amount(sentence) for sentence in said]
    if any(map(and_, with_pay, with_amount)):
        return True
    alone = [amount and len(sentence) <= _NEAR for amount, sentence in zip(with_amount, said)]
    return any(map(and_, with_pay, alone[1:])) or any(map(and_, with_pay[1:], alone))


def _has_small_amounts(lines: Sequence[str]) -> bool:
    return any(map(_IN_UNITS.search, lines)) and any(map(_TWO_DIGITS.search, lines))
