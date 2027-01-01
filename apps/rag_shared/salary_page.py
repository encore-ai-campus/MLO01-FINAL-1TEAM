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
from rag_shared.salary_words import ONLY_ONE, PAID, PAY, PERSONAL, SOME_ROLES, WEAK_PAY, YEARLY, sentences
from rag_shared.set_apart import closed_up, places_closed_up

NEAR = 300  # 단서를 찾는 거리(Microsoft Purview 의 기본값)
_RULE_BEFORE, _RULE_AFTER = 14, 10  # 규정의 말은 금액 바로 곁에서만
_STAFF_NUMBER = re.compile(r"사번|(?:직원|사원)\s?번호")
_ROLES = re.compile(f"{ONLY_ONE.pattern}|{SOME_ROLES.pattern}")  # 문장에서 보는 직책
_HEADING = re.compile(r"^(#{1,6})\s", re.M)
_IN_UNITS = re.compile(r"단위\s*+[:：]?\s*+[십백천만억]*+\s*+원")  # `단위: 백만원` 이면 두 자리 수도 금액
_MONEY_CLUE = re.compile(r"[원십백천만억,연월매|]")
_HAS_LETTER = re.compile(r"[가-힣A-Za-z]")
TWO_DIGITS = re.compile(r"(?<![\d,.])\d\d(?![\d,.%])")
TITLE_END = "\n\n"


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
        self._columns_of_people: dict[str, bool] = {}
        self._closed: dict[str, str] = {}
        self._letters: dict[str, bool] = {}
        self._heads, self._above = [0], [(0,)]
        above: list[tuple[int, int]] = []  # (깊이, 토막)
        for m in _HEADING.finditer(self.text):
            above = [one for one in above if one[0] < len(m[1])]
            self._heads.append(m.start())
            self._above.append((0, *(unit for _, unit in above)))
            above.append((len(m[1]), self.unit_at(m.start())))
        self._heads.append(len(self.text))

    @cached_property
    def columns(self) -> ColumnNames:
        return ColumnNames(self.text)

    @cached_property
    def tables(self) -> Tables:
        return Tables(self.text, self.who)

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

    def _closed_up(self, unit: str) -> str:
        if unit not in self._closed:
            self._closed[unit] = closed_up(unit)
        return self._closed[unit]

    def _matches(self, text: str, has: Callable[[str], object]) -> bool:
        if has(text):
            return True
        closed = self._closed_up(text)
        return closed != text and bool(has(closed))

    def _marks(self, has: Callable[[str], object]) -> Marks:
        """적힌 대로 읽은 것과 벌어진 글자를 붙여 읽은 것 가운데 하나라도: 붙이면 `허준 님 월` 의 이름이 `님월` 에 묻힘."""
        cache: dict[str, bool] = {}
        marks: list[bool] = []
        for unit in self.units:
            if unit not in cache:
                cache[unit] = self._matches(unit, has)
            marks.append(cache[unit])
        return Marks(marks)

    def _has_letter(self, unit: str) -> bool:
        if unit not in self._letters:
            self._letters[unit] = _HAS_LETTER.search(unit) is not None
        return self._letters[unit]

    def _letter_marks(self, has: Callable[[str], object]) -> Marks:
        cache: dict[str, bool] = {}
        marks: list[bool] = []
        for unit in self.units:
            if unit not in cache:
                cache[unit] = self._has_letter(unit) and self._matches(unit, has)
            marks.append(cache[unit])
        return Marks(marks)

    @cached_property
    def pay(self) -> Marks:
        return self._marks(PAY.search)

    @cached_property
    def weak(self) -> Marks:
        return self._marks(WEAK_PAY.search)

    @cached_property
    def personal(self) -> Marks:
        return self._letter_marks(PERSONAL.search)

    @cached_property
    def one_role(self) -> Marks:
        return self._letter_marks(lambda unit: (ONLY_ONE if "|" in unit else _ROLES).search(unit))

    def names_someone(self, column: str) -> bool:
        """열의 이름이 사람인지. 같은 열의 금액마다 다시 보지 않음."""
        if column not in self._columns_of_people:
            self._columns_of_people[column] = self.who.is_someone(column)
        return self._columns_of_people[column]

    @cached_property
    def _unasked(self) -> list[str]:
        """담당 · 문의 · 작성 이름표의 사람을 지운 토막. 그 사람은 다른 문장에 있는 급여의 주인이 아님."""
        cache: dict[str, str] = {}
        result: list[str] = []
        for unit in self.units:
            if unit not in cache:
                cache[unit] = self.who.without_asked(unit)
            result.append(cache[unit])
        return result

    def _apart(self, marks: Marks, has: Callable[[str], object]) -> Marks:
        """이름표의 사람을 빼고 다시 봄."""
        if not marks.is_anywhere:
            return marks
        cache: dict[str, bool] = {}

        def is_left(unit: str, left: str) -> bool:
            if left == unit:
                return True
            if left not in cache:
                cache[left] = self._matches(left, has)
            return cache[left]
        return Marks([on and is_left(unit, left) for on, unit, left in zip(marks.at, self.units, self._unasked)])

    def _is_someone(self, unit: str) -> bool:
        """명부가 없는 곳(저절로 가리는 사유 · 질문 · 내보내기)에서는 직함 앞의 말이 이름의 꼴이 아니어도 사람."""
        if self._staff is None:  # 표의 줄에는 `정규직 사원` 같은 종류가 많아 이름의 꼴까지만
            names = self.who.names_someone_like_a_name if "|" in unit else self.who.names_a_person
            return self.who.is_someone(unit) or names(unit)
        return self.who.is_someone(unit)

    @cached_property
    def person_beside(self) -> Marks:
        """금액과 같은 문장에서 볼 때. 이름표의 사람도."""
        return self._letter_marks(self._is_someone)

    @cached_property
    def person(self) -> Marks:
        return self._apart(self.person_beside, self._is_someone)

    @cached_property
    def maybe(self) -> Marks:
        """드문 성씨의 이름일 수도 있는 말. 표의 줄에는 종류의 이름이 많아 보지 않음."""
        def has(unit: str) -> bool:
            return "|" not in unit and self.who.may_name_a_person(unit)
        return self._apart(self._letter_marks(has), has)

    @cached_property
    def named(self) -> Marks:
        return self._apart(self._letter_marks(self.who.introduces_someone), self.who.introduces_someone)

    @cached_property
    def in_units(self) -> Marks:
        return self._marks(_IN_UNITS.search)

    @cached_property
    def has_someone(self) -> bool:
        return self.staff.is_anywhere or self.named.is_anywhere

    def _has_person_column(self) -> bool:
        if "|" not in self.text:
            return False
        heads = {id(head): head for head in self.columns._lines[1] if head}
        cols = {col for head in heads.values() for col in set(head) if col}
        return any(self.names_someone(col) for col in cols)

    @cached_property
    def has_any_money_clue(self) -> bool:
        """단위 · 쉼표 · 연/월 · 표 · 급여 낱말이 하나라도 있는지. 없으면 어느 수도 금액이 아님."""
        return _MONEY_CLUE.search(self.text) is not None or self.pay.is_anywhere

    @cached_property
    def has_any_person(self) -> bool:
        """이 글 어딘가에 사람 단서가 하나라도 있는지. 없으면 어느 금액도 점수가 0."""
        checks = (
            lambda: bool(self._staff_places),
            lambda: self.signed,
            lambda: self.person_beside.is_anywhere,
            lambda: self.one_role.is_anywhere,
            lambda: self.personal.is_anywhere,
            lambda: self.named.is_anywhere,
            lambda: self.maybe.is_anywhere,
            lambda: self.tables.has_people,
            self._has_person_column,
        )
        return any(check() for check in checks)

    @cached_property
    def signed(self) -> bool:
        return self.who.has_signed(self.text)

    def _staff_marks(self, needs: Needs, is_beside: bool = False) -> Marks:
        """직원 명부에 있는 사람. `needs` 는 이미 있는 단서."""
        marks = [False] * len(self.units)
        for one in self._staff_places:
            unit = self.unit_at(one.start)
            is_asked = self._unasked[unit][one.start - self.starts[unit]].isspace() and not one.is_paid
            is_owner = is_beside or not is_asked
            marks[unit] |= is_owner and one.needs <= needs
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
        """적힌 대로 읽은 것과 벌어진 글자를 붙여 읽은 것."""
        if self._staff is None:
            return []
        cache: dict[str, tuple[list[int], list[Listed]]] = {}
        closed: list[Listed] = []
        for start, unit in zip(self.starts, self.units):
            if unit not in cache:
                places = places_closed_up(unit)
                cache[unit] = (places, list(self._staff.places(closed_up(unit))) if places else [])
            places, found = cache[unit]
            closed.extend(one._replace(start=start + places[one.start], end=start + places[one.end - 1] + 1) for one in found)
        return [*self._staff.places(self.text), *closed]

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
