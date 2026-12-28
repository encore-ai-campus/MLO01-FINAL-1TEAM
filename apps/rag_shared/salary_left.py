"""가린 뒤에도 급여로 보이는 금액이 남았는지. 하나라도 있으면 사람이 본 뒤에 게시함.

특정 사람의 급여는 글의 모양으로 다 찾을 수 없어(`salary.py` 는 확실한 것만 가림) 여기서는 넓고 단순하게 봄. 둘 가운데 하나면 듦.
- 급여 낱말과 금액이 한 절(위 제목과 문서 제목까지)에 있음. 누구의 것인지 묻지 않아 직급별 기준표도 듦.
  표와 짧은 줄의 금액은 모두, 긴 글은 낱말이 같은 문장이나 바로 앞뒤 문장에 있을 때.
- 틀림없는 사람의 이름과 분명한 금액이 한 문서(제목까지)에 있음. 급여 낱말이 없어도 됨.
"""
import re
from collections.abc import Callable, Iterator, Sequence
from operator import and_, or_

from rag_shared.person_names import People, people
from rag_shared.salary_table import is_person_label
from rag_shared.salary_words import UNITS, WIDE_PAY, closed_up, has_amount, has_money, sentences

_IN_UNITS = re.compile(rf"단위\s*+[:：]?\s*+[{UNITS}]*+\s*+원")  # `단위: 백만원` 이면 두 자리 수도 금액
_TWO_DIGITS = re.compile(r"(?<!\d)\d{2,}(?!\d)")
_CELL_END = re.compile(r"[|\t]|</t[dhr]>")
_SHORT = 50  # 이보다 짧은 줄이나 칸은 글이 아니라 서식의 값
_NEAR = 100  # 이보다 짧은 문장만 앞뒤 문장에 이어 읽고, 직함 없는 이름을 찾음
_HEADING = re.compile(r"(#{1,6})\s(.*)")


def pay_left(title: str, masked: str, titles: tuple[str, ...] = ()) -> int:
    """급여로 보이는 금액이 남은 절의 수. 제목에 금액이 있으면 하나로 셈.
    적힌 대로 읽은 것과 벌어진 글자를 붙여 읽은 것 가운데 하나라도 걸리면 듦: 붙이면 `허준 님 월` 의 이름이 `님월` 에 묻힘."""
    readings = [(read(title), list(_sections(masked, read))) for read in (str, closed_up)]
    lines = (line for head, sections in readings for line in (head, *(line for headings, body in sections for line in (*headings[-1:], *body))))
    who = people(titles)
    names_a_person = any(_mentions_a_person(line, who) for line in lines)
    return sum(map(or_, *(_shown(head, sections, names_a_person) for head, sections in readings)))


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


def _sections(text: str, read: Callable[[str], str]) -> Iterator[tuple[list[str], list[str]]]:
    """(이 절의 제목과 그 위의 제목들, 줄들)."""
    above: list[tuple[int, str]] = []
    lines: list[str] = []
    for line in text.split("\n"):
        if m := _HEADING.match(line):
            yield [heading for _, heading in above], lines
            above = [*((level, heading) for level, heading in above if level < len(m[1])), (len(m[1]), read(m[2]))]
            lines = []
        elif line.strip():
            lines.append(read(line))
    yield [heading for _, heading in above], lines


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
