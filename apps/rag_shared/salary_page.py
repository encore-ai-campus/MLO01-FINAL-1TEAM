"""급여를 찾을 글 하나: 문장과 표의 줄로 나누고, 토막마다 급여 낱말 · 사람 · 이름표가 있는지 한 번만 셈. 점수는 `salary`."""
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable
from functools import cached_property
from itertools import accumulate
from typing import NamedTuple

from rag_shared.column_names import ColumnNames
from rag_shared.person_names import Listed, Needs, People, Staff
from rag_shared.salary_table import Tables
from rag_shared.salary_words import FORM, NOTICE, ONLY_ONE, PAID, PAY, PERSONAL, SOME_ROLES, WEAK_PAY, YEARLY, sentences
from rag_shared.set_apart import closed_up

NEAR = 300  # 단서를 찾는 거리(Microsoft Purview 의 기본값)
_RULE_BEFORE, _RULE_AFTER = 14, 10  # 규정의 말은 금액 바로 곁에서만
_STAFF_NUMBER = re.compile(r"사번|(?:직원|사원)\s?번호")
_ROLES = re.compile(f"{ONLY_ONE.pattern}|{SOME_ROLES.pattern}")  # 문장에서 보는 직책
_HEADING = re.compile(r"^(#{1,6})\s", re.M)
_IN_UNITS = re.compile(r"단위\s*+[:：]?\s*+[십백천만억]*+\s*+원")  # `단위: 백만원` 이면 두 자리 수도 금액
TWO_DIGITS = re.compile(r"(?<![\d,.])\d\d(?![\d,.%])")
TITLE_END = "\n\n"
_LINE = re.compile(r"\S[^\n]*")
_INK = re.compile(r"\S")


class Amount(NamedTuple):
    start: int
    end: int
    unit: int  # 몇 번째 토막
    near: str  # 바로 곁의 글
    column: str  # 열의 이름
    is_paid: bool  # `월 350` 처럼 연 · 월이 바로 앞에 있음


class Window(NamedTuple):
    units: range  # 앞뒤 `NEAR` 자에 걸치는 토막들
    above: tuple[int, ...]  # 문서 제목과, 이 절을 덮는 위의 제목들


class Marks:
    """토막마다 어떤 단서가 있는지. 거리 안에 있는지는 앞에서부터 센 수로 바로 답함: 금액마다 글을 다시 읽지 않음."""

    def __init__(self, marks: list[bool]) -> None:
        self.at = marks
        self._until = [0, *accumulate(marks)]
        self.is_anywhere = self._until[-1] > 0

    def near(self, window: Window) -> bool:
        return self._until[window.units.stop] > self._until[window.units.start] or any(self.at[i] for i in window.above)


class Page:
    """제목과 본문을 문장과 표의 줄로 나눈 것."""

    def __init__(self, title: str, body: str, who: People, staff: Staff | None) -> None:
        self.text = f"{title}{TITLE_END}{body}"
        self.who, self._staff = who, staff
        self.starts, self.units = [], []
        at = 0
        for line in self.text.split("\n"):
            units = [(0, line)] if "|" in line else [*sentences(line)]
            self.starts += [at + start for start, _ in units]
            self.units += [unit for _, unit in units]
            at += len(line) + 1
        self.columns, self.tables = ColumnNames(self.text), Tables(self.text, who)
        self._columns_of_people: dict[str, bool] = {}
        self._heads, self._above = [0], [(0,)]
        above: list[tuple[int, int]] = []  # (깊이, 토막)
        for m in _HEADING.finditer(self.text):
            above = [one for one in above if one[0] < len(m[1])]
            self._heads.append(m.start())
            self._above.append((0, *(unit for _, unit in above)))
            above.append((len(m[1]), self.unit_at(m.start())))
        self._heads.append(len(self.text))
        first_line = _LINE.search(self.text, len(title) + len(TITLE_END))
        self._opening = bisect_left(self.starts, first_line.end() if first_line else len(self.text))  # 제목과 첫 줄의 토막 수

    def unit_at(self, place: int) -> int:
        return bisect_right(self.starts, place) - 1

    def window(self, start: int, end: int) -> Window:
        head = bisect_right(self._heads, start, hi=len(self._heads) - 1) - 1
        first = self.unit_at(max(start - NEAR, self._heads[head]))
        right = min(end + NEAR, self._heads[head + 1])
        return Window(range(first, max(first + 1, bisect_left(self.starts, right))), self._above[head])

    def amount(self, line: str, at: int, start: int, end: int) -> Amount:
        """`at` 에서 시작하는 줄의 `start` ~ `end`."""
        near = line[max(0, start - _RULE_BEFORE):end + _RULE_AFTER]
        is_paid = YEARLY.search(line[max(0, start - 10):start]) is not None
        return Amount(at + start, at + end, self.unit_at(at + start), near, self.columns.of(at + start).name, is_paid)

    def small_amounts(self, line: str) -> set[tuple[int, int]]:
        """`단위: 백만원` 이 적힌 글의 표에서 두 자리 수."""
        return {m.span() for m in TWO_DIGITS.finditer(line)} if self._has_units and "|" in line else set()

    @cached_property
    def _has_units(self) -> bool:
        return _IN_UNITS.search(self.text) is not None

    def _marks(self, has: Callable[[str], object]) -> Marks:
        """적힌 대로 읽은 것과 벌어진 글자를 붙여 읽은 것 가운데 하나라도: 붙이면 `허준 님 월` 의 이름이 `님월` 에 묻힘."""
        return Marks([bool(has(unit) or has(closed_up(unit))) for unit in self.units])

    @cached_property
    def pay(self) -> Marks:
        return self._marks(PAY.search)

    @cached_property
    def weak(self) -> Marks:
        return self._marks(WEAK_PAY.search)

    @cached_property
    def personal(self) -> Marks:
        """한 사람에게 주는 문서의 이름."""
        marks = self._marks(PERSONAL.search).at
        opening = (NOTICE.search(closed_up(unit)) is not None for unit in self.units[:self._opening])
        return Marks([*(a or b for a, b in zip(marks, opening)), *marks[self._opening:]])

    @cached_property
    def one_role(self) -> Marks:
        return self._marks(lambda unit: (ONLY_ONE if "|" in unit else _ROLES).search(unit))

    def names_someone(self, column: str) -> bool:
        """열의 이름이 사람인지. 같은 열의 금액마다 다시 보지 않음."""
        if column not in self._columns_of_people:
            self._columns_of_people[column] = self.who.is_someone(column)
        return self._columns_of_people[column]

    @cached_property
    def _unasked(self) -> list[str]:
        """담당 · 문의 · 작성 이름표의 사람을 지운 토막. 그 사람은 다른 문장에 있는 급여의 주인이 아님."""
        in_form = self._marks(FORM.search).is_anywhere
        return [self.who.without_asked(unit, in_form) for unit in self.units]

    def _apart(self, marks: Marks, has: Callable[[str], object]) -> Marks:
        """이름표의 사람을 빼고 다시 봄."""
        def is_left(unit: str, left: str) -> bool:
            return left == unit or bool(has(left)) or bool(has(closed_up(left)))
        return Marks([on and is_left(unit, left) for on, unit, left in zip(marks.at, self.units, self._unasked)])

    @cached_property
    def person_beside(self) -> Marks:
        """금액과 같은 문장에서 볼 때. 이름표의 사람도."""
        return self._marks(self.who.is_someone)

    @cached_property
    def person(self) -> Marks:
        return self._apart(self.person_beside, self.who.is_someone)

    @cached_property
    def maybe(self) -> Marks:
        """드문 성씨의 이름일 수도 있는 말. 표의 줄에는 종류의 이름이 많아 보지 않음."""
        def has(unit: str) -> bool:
            return "|" not in unit and self.who.may_name_a_person(unit)
        return self._apart(self._marks(has), has)

    @cached_property
    def named(self) -> Marks:
        return self._apart(self._marks(self.who.introduces_someone), self.who.introduces_someone)

    @cached_property
    def in_units(self) -> Marks:
        return self._marks(_IN_UNITS.search)

    @cached_property
    def has_someone(self) -> bool:
        return self.staff.is_anywhere or self.named.is_anywhere

    @cached_property
    def signed(self) -> bool:
        return self.who.has_signed(self.text)

    def _staff_marks(self, needs: Needs, is_beside: bool = False) -> Marks:
        """직원 명부에 있는 사람. `needs` 는 이미 있는 단서."""
        marks = [False] * len(self.units)
        for one in self._staff_places:
            unit = self.unit_at(one.start)
            is_asked = not is_beside and self._unasked[unit][one.start - self.starts[unit]].isspace()
            marks[unit] |= one.needs <= needs and not is_asked
        return Marks(marks)

    @cached_property
    def staff_beside(self) -> Marks:
        """급여를 말하는 글 · 금액과 같은 문장에서 볼 때. 이름표의 사람도."""
        return self._staff_marks(Needs.PAY_BESIDE, is_beside=True)

    @cached_property
    def staff_paid(self) -> Marks:
        """`월 412만 원` 과 같은 문장에서 볼 때."""
        return self._staff_marks(Needs.PAY_BESIDE)

    @cached_property
    def staff(self) -> Marks:
        """급여를 말하는 글이 가까울 때."""
        return self._staff_marks(Needs.PAY_NEAR)

    @cached_property
    def sure_staff(self) -> Marks:
        return self._staff_marks(Needs.NOTHING)

    @cached_property
    def _staff_places(self) -> list[Listed]:
        return [*self._staff.places(self.text)] if self._staff else []

    @cached_property
    def nameless(self) -> str:
        """명부의 이름을 `_` 로 바꾼 글: `연봉 5400 조현기` 의 `조` 는 단위가 아님."""
        parts, end = [], 0
        for one in self._staff_places:
            if not one.is_number and one.start >= end:  # `Olivia Han` 안의 `Han` 은 이미 바꿈
                parts += [self.text[end:one.start], _INK.sub("_", self.text[one.start:one.end])]
                end = one.end
        return "".join([*parts, self.text[end:]])

    def is_a_number(self, place: int) -> bool:
        """번호 · 날짜의 칸이거나 직원의 사번: 금액이 아님."""
        return self.tables.is_a_number(place) or any(one.start <= place < one.end for one in self._staff_numbers.get(self.unit_at(place), ()))

    @cached_property
    def _staff_numbers(self) -> dict[int, list[Listed]]:
        """토막 → 그 안의 사번."""
        found = defaultdict(list)
        for one in self._staff_places:
            if one.is_number:
                found[self.unit_at(one.start)].append(one)
        return found

    def is_told(self, window: Window) -> bool:
        """급여를 말하는 글이나 `월 412만 원` 같은 금액, `사번` 이라는 말이 가까움."""
        return self.pay.near(window) or self._hinted.near(window)

    @cached_property
    def _hinted(self) -> Marks:
        return self._marks(lambda unit: _STAFF_NUMBER.search(unit) or PAID.search(unit))
