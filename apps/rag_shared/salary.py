"""급여로 보이는 금액마다의 점수(계획 8.6, 2026-12-29 사용자: 사람이 없는 기준표 · 규정은 걸리지 않고, 특정 사람의 것만).

주된 단서는 금액이고, 급여를 말하는 글과 사람이 얼마나 가까운지로 올림. 가까운 것: 같은 문장이나 표의 줄, 그다음 앞뒤 300자(제목 줄을 넘지 않음)와 문서 제목.
명부에 있는 사람이 주인인지를 먼저 정함(`_owner`, 계획 8.11 의 약속 둘): 그 금액은 `UNSURE` 아래로 내려가지 않음. 빼는 규칙은 그 뒤의 점수에만 들음.
사람이 없으면 0. 한도 · 예산 같은 규정의 말이 금액 곁에 있으면 내림. 점수는 잰 확률이 아니라 정한 값이고, 몇부터 걸린 것으로 볼지는 부르는 쪽이 정함.
"""
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterator
from functools import cached_property
from itertools import accumulate
from typing import NamedTuple

from rag_shared.column_names import ColumnNames
from rag_shared.person_names import Listed, Needs, People, Staff
from rag_shared.salary_table import Tables
from rag_shared.salary_words import FORM, NOTICE, ONLY_ONE, PAID, PAY, PERSONAL, RULE, SOME_ROLES, WEAK_PAY, YEARLY, amount_spans, is_clear_amount, sentences
from rag_shared.set_apart import closed_up

SALARY_NOTICES = ("SALARY_HIDDEN", "SALARY_LEFT")  # 판의 경고 이름: 특정 사람의 급여, 확인이 필요한 것
_UNSURE = 0.3  # 명부에 있는 사람의 급여가 받는 가장 낮은 점수
_NO_PAY = 0.6  # 급여 낱말이 가까이 없는 금액이 받는 가장 높은 점수
NEAR = 300  # 단서를 찾는 거리(Microsoft Purview 의 기본값)
_RULE_BEFORE, _RULE_AFTER = 14, 10  # 규정의 말은 금액 바로 곁에서만
_STAFF_NUMBER = re.compile(r"사번|(?:직원|사원)\s?번호")
_NOT_MONEY = re.compile(r"(?:사번|번호|코드)[\s:：|)]*\d+$|(?<![A-Za-z])[A-Za-z]{1,2}\d+$|(?<!\d)(?:19|20)\d\d(?:0\d|1[0-2])[0-3]\d$")  # 번호와 날짜
_AFTER_PAY = re.compile(rf"(?:{PAY.pattern})[은는이가]?[\s:：|]*$", re.I)  # `연봉 5200`
_COMMAS = re.compile(r"^[^,\t]{1,30}(?:[,\t][^,\t]{0,30}){1,40}$")  # 쉼표나 탭으로 칸을 나눈 줄
_ROLES = re.compile(f"{ONLY_ONE.pattern}|{SOME_ROLES.pattern}")  # 문장에서 보는 직책
_SHORT = 50  # 이보다 짧은 줄은 글이 아니라 서식의 값
_HEADING = re.compile(r"^(#{1,6})\s", re.M)
_IN_UNITS = re.compile(r"단위\s*+[:：]?\s*+[십백천만억]*+\s*+원")  # `단위: 백만원` 이면 두 자리 수도 금액
_TWO_DIGITS = re.compile(r"(?<![\d,.])\d\d(?![\d,.%])")
_TITLE_END = "\n\n"
_LINE = re.compile(r"\S[^\n]*")
_INK = re.compile(r"\S")


class Pay(NamedTuple):
    start: int
    end: int
    score: float


class _Amount(NamedTuple):
    start: int
    end: int
    unit: int  # 몇 번째 토막
    near: str  # 바로 곁의 글
    column: str  # 열의 이름
    is_paid: bool  # `월 350` 처럼 연 · 월이 바로 앞에 있음


class _Window(NamedTuple):
    units: range  # 앞뒤 `NEAR` 자에 걸치는 토막들
    above: tuple[int, ...]  # 문서 제목과, 이 절을 덮는 위의 제목들


class _Marks:
    """토막마다 어떤 단서가 있는지. 거리 안에 있는지는 앞에서부터 센 수로 바로 답함: 금액마다 글을 다시 읽지 않음."""

    def __init__(self, marks: list[bool]) -> None:
        self.at = marks
        self._until = [0, *accumulate(marks)]
        self.is_anywhere = self._until[-1] > 0

    def near(self, window: _Window) -> bool:
        return self._until[window.units.stop] > self._until[window.units.start] or any(self.at[i] for i in window.above)


class _Page:
    """제목과 본문을 문장과 표의 줄로 나눈 것."""

    def __init__(self, title: str, body: str, who: People, staff: Staff | None) -> None:
        self.text = f"{title}{_TITLE_END}{body}"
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
        first_line = _LINE.search(self.text, len(title) + len(_TITLE_END))
        self._opening = bisect_left(self.starts, first_line.end() if first_line else len(self.text))  # 제목과 첫 줄의 토막 수

    def unit_at(self, place: int) -> int:
        return bisect_right(self.starts, place) - 1

    def window(self, start: int, end: int) -> _Window:
        head = bisect_right(self._heads, start, hi=len(self._heads) - 1) - 1
        first = self.unit_at(max(start - NEAR, self._heads[head]))
        right = min(end + NEAR, self._heads[head + 1])
        return _Window(range(first, max(first + 1, bisect_left(self.starts, right))), self._above[head])

    def amount(self, line: str, at: int, start: int, end: int) -> _Amount:
        """`at` 에서 시작하는 줄의 `start` ~ `end`."""
        near = line[max(0, start - _RULE_BEFORE):end + _RULE_AFTER]
        is_paid = YEARLY.search(line[max(0, start - 10):start]) is not None
        return _Amount(at + start, at + end, self.unit_at(at + start), near, self.columns.of(at + start).name, is_paid)

    def small_amounts(self, line: str) -> set[tuple[int, int]]:
        """`단위: 백만원` 이 적힌 글의 표에서 두 자리 수."""
        return {m.span() for m in _TWO_DIGITS.finditer(line)} if self._has_units and "|" in line else set()

    @cached_property
    def _has_units(self) -> bool:
        return _IN_UNITS.search(self.text) is not None

    def _marks(self, has: Callable[[str], object]) -> _Marks:
        """적힌 대로 읽은 것과 벌어진 글자를 붙여 읽은 것 가운데 하나라도: 붙이면 `허준 님 월` 의 이름이 `님월` 에 묻힘."""
        return _Marks([bool(has(unit) or has(closed_up(unit))) for unit in self.units])

    @cached_property
    def pay(self) -> _Marks:
        return self._marks(PAY.search)

    @cached_property
    def weak(self) -> _Marks:
        return self._marks(WEAK_PAY.search)

    @cached_property
    def personal(self) -> _Marks:
        """한 사람에게 주는 문서의 이름."""
        marks = self._marks(PERSONAL.search).at
        opening = (NOTICE.search(closed_up(unit)) is not None for unit in self.units[:self._opening])
        return _Marks([*(a or b for a, b in zip(marks, opening)), *marks[self._opening:]])

    @cached_property
    def one_role(self) -> _Marks:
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

    def _apart(self, marks: _Marks, has: Callable[[str], object]) -> _Marks:
        """이름표의 사람을 빼고 다시 봄."""
        return _Marks([on and (left == unit or bool(has(left) or has(closed_up(left)))) for on, unit, left in zip(marks.at, self.units, self._unasked)])

    @cached_property
    def person_beside(self) -> _Marks:
        """금액과 같은 문장에서 볼 때. 이름표의 사람도."""
        return self._marks(self.who.is_someone)

    @cached_property
    def person(self) -> _Marks:
        return self._apart(self.person_beside, self.who.is_someone)

    @cached_property
    def maybe(self) -> _Marks:
        """드문 성씨의 이름일 수도 있는 말. 표의 줄에는 종류의 이름이 많아 보지 않음."""
        def has(unit: str) -> bool:
            return "|" not in unit and self.who.may_name_a_person(unit)
        return self._apart(self._marks(has), has)

    @cached_property
    def named(self) -> _Marks:
        return self._apart(self._marks(self.who.introduces_someone), self.who.introduces_someone)

    @cached_property
    def in_units(self) -> _Marks:
        return self._marks(_IN_UNITS.search)

    @cached_property
    def has_someone(self) -> bool:
        return self.staff.is_anywhere or self.named.is_anywhere

    @cached_property
    def signed(self) -> bool:
        return self.who.has_signed(self.text)

    def _staff_marks(self, needs: Needs, is_beside: bool = False) -> _Marks:
        """직원 명부에 있는 사람. `needs` 는 이미 있는 단서."""
        marks = [False] * len(self.units)
        for one in self._staff_places:
            unit = self.unit_at(one.start)
            is_asked = not is_beside and self._unasked[unit][one.start - self.starts[unit]].isspace()
            marks[unit] |= one.needs <= needs and not is_asked
        return _Marks(marks)

    @cached_property
    def staff_beside(self) -> _Marks:
        """급여를 말하는 글 · 금액과 같은 문장에서 볼 때. 이름표의 사람도."""
        return self._staff_marks(Needs.PAY_BESIDE, is_beside=True)

    @cached_property
    def staff_paid(self) -> _Marks:
        """`월 412만 원` 과 같은 문장에서 볼 때."""
        return self._staff_marks(Needs.PAY_BESIDE)

    @cached_property
    def staff(self) -> _Marks:
        """급여를 말하는 글이 가까울 때."""
        return self._staff_marks(Needs.PAY_NEAR)

    @cached_property
    def sure_staff(self) -> _Marks:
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

    def is_told(self, window: _Window) -> bool:
        """급여를 말하는 글이나 `월 412만 원` 같은 금액, `사번` 이라는 말이 가까움."""
        return self.pay.near(window) or self._hinted.near(window)

    @cached_property
    def _hinted(self) -> _Marks:
        return self._marks(lambda unit: _STAFF_NUMBER.search(unit) or PAID.search(unit))


def pay_scores(title: str, body: str, who: People, staff: Staff | None = None) -> tuple[list[Pay], list[Pay]]:
    """(제목의 금액, 본문의 금액). 자리는 각각 제목과 본문의 것이고, 점수가 0 인 것은 뺌.
    `staff` 는 직원 명부. 문서에서만 주고, 저절로 가리는 곳은 이름의 꼴로만 봄."""
    page = _Page(title, body, who, staff)
    offset = len(title) + len(_TITLE_END)
    found = [Pay(one.start, one.end, score) for one in _amounts(page) if (score := _score(page, one)) > 0]
    return [one for one in found if one.start < offset], [Pay(one.start - offset, one.end - offset, one.score) for one in found if one.start >= offset]


def _amounts(page: _Page) -> Iterator[_Amount]:
    at = 0
    for line, nameless in zip(page.text.split("\n"), page.nameless.split("\n")):
        found = (page.amount(line, at, start, end) for start, end in sorted(amount_spans(nameless).union(page.small_amounts(line))))
        yield from (one for one in found if _is_money(page, one))
        at += len(line) + 1


def _is_money(page: _Page, one: _Amount) -> bool:
    """단위도 쉼표도 없는 수는 급여를 말하는 글이 같은 문장이나 칸에 있거나, 급여를 말하는 곳에 있는 사람 표의 값일 때만."""
    window, words = page.window(one.start, one.end), page.text[one.start:one.end]
    if _TWO_DIGITS.fullmatch(words):
        return page.in_units.near(window) and page.tables.is_about_people(one.start)
    if is_clear_amount(words):
        return True
    before = page.text[max(0, one.start - 12):one.start]
    if _NOT_MONEY.search(before + words) or (page.is_a_number(one.start) and not _AFTER_PAY.search(before)):
        return False
    if one.is_paid or _says_pay(page, one):
        return True
    is_told = len(words) > 6 or _is_a_persons_cell(page, one)
    return is_told and page.pay.near(window)


def _is_a_persons_cell(page: _Page, one: _Amount) -> bool:
    if page.tables.is_about_people(one.start):
        return True
    names_someone = page.staff_beside.at[one.unit] or page.person_beside.at[one.unit]
    return names_someone and _COMMAS.search(page.units[one.unit]) is not None


def _says_pay(page: _Page, one: _Amount) -> bool:
    """급여를 말하는 글이 금액과 같은 문장이나 칸에 있음. 사람마다 급여를 적은 표는 모든 칸(합계 · 식대)."""
    in_words = page.pay.at[one.unit] or PAY.search(one.column) is not None
    return in_words or page.tables.is_ledger(one.start)


def _score(page: _Page, one: _Amount) -> float:
    window = page.window(one.start, one.end)
    says_pay = _says_pay(page, one)
    owner = _owner(page, one, window, says_pay)
    person = owner or _person(page, one, window, says_pay)
    if not person:
        return 0
    is_ledger = page.tables.is_ledger(one.start) if person < 0.3 else page.tables.is_of_pay(one.start) or page.tables.is_ledger(one.start)
    says_pay |= is_ledger
    is_rule = not is_ledger and RULE.search(f"{one.column}\n{one.near}") is not None
    if says_pay:
        pay = 0.4
    elif page.pay.near(window):
        pay = 0.3
    else:
        pay = 0.2 if one.is_paid or page.weak.at[one.unit] else 0
    if not pay:  # 급여를 말하지 않아도 직원의 이름과 금액이 가까우면 사람이 봄
        return _UNSURE if owner and not is_rule else 0
    score = pay + person if pay > 0.2 else min(pay + person, _NO_PAY)
    return round(max(score - 0.3 * is_rule, _UNSURE if owner else 0), 2)


def _owner(page: _Page, one: _Amount, window: _Window, says_pay: bool) -> float:
    """명부에 있는 사람이 이 금액의 주인인지: 같은 문장이나 표의 줄 0.5, 가까운 곳 0.4. 이름표의 사람은 같은 문장이 급여를 말할 때만."""
    near = page.staff if says_pay or page.is_told(window) else page.sure_staff
    beside = page.staff_beside if says_pay else page.staff_paid if one.is_paid else near
    if beside.at[one.unit]:
        return 0.5
    return 0.4 if near.near(window) and not page.tables.is_scale(one.start) else 0


def _person(page: _Page, one: _Amount, window: _Window, says_pay: bool) -> float:
    """명부에 없는 사람이 얼마나 가까운지. 직급별 기준표의 앞뒤에 있는 사람은 그 금액의 주인이 아님."""
    has_role = page.one_role.at[one.unit] and not page.tables.is_scale(one.start)
    is_told = has_role or page.signed
    owns_pay = says_pay and is_told
    return 0.4 if owns_pay or _is_in_row(page, one, says_pay) else _person_nearby(page, one, window, says_pay)


def _is_in_row(page: _Page, one: _Amount, says_pay: bool) -> bool:
    """사람이 금액과 같은 문장이나 표의 줄 · 열에 있음."""
    if page.tables.is_about_people(one.start):
        return True
    person = page.person_beside if says_pay else page.person
    return False if page.tables.is_scale(one.start) else person.at[one.unit] or page.names_someone(one.column)


def _person_nearby(page: _Page, one: _Amount, window: _Window, says_pay: bool) -> float:
    if page.tables.is_scale(one.start):
        return 0.1 if page.staff.near(window) or page.named.near(window) else 0
    is_form = one.column or len(page.units[one.unit]) <= _SHORT
    if is_form and page.named.near(window):
        return 0.3
    if page.person.near(window) or page.maybe.near(window):
        return 0.2
    is_told = says_pay and page.has_someone
    return 0.1 if is_told or page.personal.near(window) else 0
