"""급여로 보이는 금액마다의 점수(계획 8.6, 2026-12-29 사용자: 사람이 없는 기준표 · 규정은 걸리지 않고, 특정 사람의 것만).

주된 단서는 금액이고, 급여를 말하는 글과 사람이 얼마나 가까운지로 올림. 가까운 것: 같은 문장이나 표의 줄, 그다음 앞뒤 300자(제목 줄을 넘지 않음)와 문서 제목.
명부에 있는 사람이 주인인지를 먼저 정함(`_owner`, 계획 8.11 의 약속 둘): 그 금액은 `_UNSURE` 아래로 내려가지 않음. 빼는 규칙은 그 뒤의 점수에만 들음.
사람이 없으면 0. 한도 · 예산 같은 규정의 말이 금액 곁에 있으면 내림. 점수는 잰 확률이 아니라 정한 값이고, 몇부터 걸린 것으로 볼지는 부르는 쪽이 정함.
"""
import re
from collections.abc import Iterator
from typing import NamedTuple

from rag_shared.person_names import People, Staff
from rag_shared.salary_page import TITLE_END, TWO_DIGITS, Amount, Page, Window
from rag_shared.salary_words import PAY, RULE, amount_spans, is_clear_amount

SALARY_NOTICES = ("SALARY_HIDDEN", "SALARY_LEFT")  # 판의 경고 이름: 특정 사람의 급여, 확인이 필요한 것
_UNSURE = 0.3  # 명부에 있는 사람의 급여가 받는 가장 낮은 점수
_NO_PAY = 0.6  # 급여 낱말이 가까이 없는 금액이 받는 가장 높은 점수
_NOT_MONEY = re.compile(r"(?:사번|번호|코드)[\s:：|)]*\d+$|(?<![A-Za-z])[A-Za-z]{1,2}\d+$|(?<!\d)(?:19|20)\d\d(?:0\d|1[0-2])[0-3]\d$")  # 번호와 날짜
_AFTER_PAY = re.compile(rf"(?:{PAY.pattern})[은는이가]?[\s:：|]*$", re.I)  # `연봉 5200`
_COMMAS = re.compile(r"^[^,\t]{1,30}(?:[,\t][^,\t]{0,30}){1,40}$")  # 쉼표나 탭으로 칸을 나눈 줄
_SHORT = 50  # 이보다 짧은 줄은 글이 아니라 서식의 값
_MAYBE_AMOUNT = re.compile(r"\d[\s,.]*+\d[\s,.]*+\d|[십백천만억원]")


class Pay(NamedTuple):
    start: int
    end: int
    score: float


def _has_possible_amount(title: str, body: str) -> bool:
    return _MAYBE_AMOUNT.search(title) is not None or _MAYBE_AMOUNT.search(body) is not None


def pay_scores(title: str, body: str, who: People, staff: Staff | None = None) -> tuple[list[Pay], list[Pay]]:
    """(제목의 금액, 본문의 금액). 자리는 각각 제목과 본문의 것이고, 점수가 0 인 것은 뺌.
    `staff` 는 직원 명부. 문서에서만 주고, 저절로 가리는 곳은 이름의 꼴로만 봄."""
    if not _has_possible_amount(title, body):
        return [], []
    page = Page(title, body, who, staff)
    if not page.has_any_money_clue or not page.has_any_person:
        return [], []
    offset = len(title) + len(TITLE_END)
    found = [Pay(one.start, one.end, score) for one in _amounts(page) if (score := _score(page, one)) > 0]
    return [one for one in found if one.start < offset], [Pay(one.start - offset, one.end - offset, one.score) for one in found if one.start >= offset]


def _amounts(page: Page) -> Iterator[Amount]:
    at = 0
    for line in page.text.split("\n"):
        found = (page.amount(line, at, start, end) for start, end in sorted(amount_spans(line).union(page.small_amounts(line))))
        yield from (one for one in found if _is_money(page, one))
        at += len(line) + 1


def _is_money(page: Page, one: Amount) -> bool:
    """단위도 쉼표도 없는 수는 급여를 말하는 글이 같은 문장이나 칸에 있거나, 급여를 말하는 곳에 있는 사람 표의 값일 때만."""
    words = page.text[one.start:one.end]
    if TWO_DIGITS.fullmatch(words):
        return page.in_units.near(page.window(one.start, one.end)) and page.tables.is_about_people(one.start)
    if is_clear_amount(words):
        return True
    return _is_about_pay(page, one, words) and not _is_a_number(page, one, words)  # 이 순서라야 급여를 말하지 않는 긴 숫자 줄이 빨리 끝남


def _is_about_pay(page: Page, one: Amount, words: str) -> bool:
    if one.is_paid or _says_pay(page, one):
        return True
    if not page.pay.is_anywhere or not page.pay.near(page.window(one.start, one.end)):
        return False
    return len(words) > 6 or _is_a_persons_cell(page, one)


def _is_a_number(page: Page, one: Amount, words: str) -> bool:
    """번호나 날짜. `연봉 5200` 처럼 급여 낱말 바로 뒤의 것은 번호의 칸이어도 아님."""
    before = page.text[max(0, one.start - 12):one.start]
    if page.is_a_number(one.start) and _AFTER_PAY.search(before) is None:
        return True
    return _NOT_MONEY.search(before + words) is not None


def _is_a_persons_cell(page: Page, one: Amount) -> bool:
    if page.tables.is_about_people(one.start):
        return True
    names_someone = page.staff_beside.at[one.unit] or page.person_beside.at[one.unit]
    return names_someone and _COMMAS.search(page.units[one.unit]) is not None


def _says_pay(page: Page, one: Amount) -> bool:
    """급여를 말하는 글이 금액과 같은 문장이나 칸에 있음. 사람마다 급여를 적은 표는 모든 칸(합계 · 식대)."""
    in_words = page.pay.at[one.unit] or PAY.search(one.column) is not None
    return in_words or page.tables.is_ledger(one.start)


def _score(page: Page, one: Amount) -> float:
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


def _owner(page: Page, one: Amount, window: Window, says_pay: bool) -> float:
    """명부에 있는 사람이 이 금액의 주인인지: 같은 문장이나 표의 줄 0.5, 가까운 곳 0.4. 이름표의 사람은 같은 문장이 급여를 말할 때만."""
    near = page.staff if says_pay or page.is_told(window) else page.sure_staff
    beside = page.staff_beside if says_pay else page.staff_paid if one.is_paid else near
    if beside.at[one.unit]:
        return 0.5
    return 0.4 if near.near(window) and not page.tables.is_scale(one.start) else 0


def _person(page: Page, one: Amount, window: Window, says_pay: bool) -> float:
    """명부에 없는 사람이 얼마나 가까운지. 직급별 기준표의 앞뒤에 있는 사람은 그 금액의 주인이 아님."""
    has_role = page.one_role.at[one.unit] and not page.tables.is_scale(one.start)
    is_told = has_role or page.signed
    owns_pay = says_pay and is_told
    return 0.4 if owns_pay or _is_in_row(page, one, says_pay) else _person_nearby(page, one, window, says_pay)


def _is_in_row(page: Page, one: Amount, says_pay: bool) -> bool:
    """사람이 금액과 같은 문장이나 표의 줄 · 열에 있음."""
    if page.tables.is_about_people(one.start):
        return True
    person = page.person_beside if says_pay else page.person
    return False if page.tables.is_scale(one.start) else person.at[one.unit] or page.names_someone(one.column)


def _person_nearby(page: Page, one: Amount, window: Window, says_pay: bool) -> float:
    if page.tables.is_scale(one.start):
        return 0.1 if page.staff.near(window) or page.named.near(window) else 0
    is_form = one.column or len(page.units[one.unit]) <= _SHORT
    if is_form and page.named.near(window):
        return 0.3
    if page.person.near(window) or page.maybe.near(window):
        return 0.2
    is_told = says_pay and page.has_someone
    return 0.1 if is_told or page.personal.near(window) else 0
