"""번호의 꼴마다의 점수(W1-R4-03A 4.3, 경계 계약 5.5). 규칙이 있는 곳은 여기 하나이고, 찾는 순서와 자리는 `cleanse.find_pii`.

꼴만 맞으면 낮고, 그 종류의 낱말이 옆이나 그 번호가 든 표의 열 이름에 있으면 높음. 계약번호처럼 다른 번호의 이름이 붙었으면 0.
점수는 잰 확률이 아니라 정한 값임: Presidio 의 한국 규칙(주민 0.5, 여권 0.1 · 0.05, 면허 0.05, 옆의 말이 있으면 +0.35 이고 적어도 0.4)을 따르고, 나머지는 그에 맞춘 값.
유선 · 070 · 대표번호는 거래처의 것이라 찾지 않음.
"""
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime
from typing import NamedTuple

from rag_shared.column_names import Column, ColumnNames
from rag_shared.set_apart import APART, closed_up

CONTEXT_CHARS = 20  # 낱말을 찾는 앞뒤 글자 수

# 하이픈 모양 글자(‐ ‑ ‒ – — ― − ﹘ ﹣ －)도 구분자로 봄. 본문은 바꾸지 않고 찾기만 넓힘(보안 검토 2026-11-30)
DASHES = "-\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"
_D = "\\" + DASHES  # 문자 클래스 안에 넣는 글자들(앞의 ASCII 하이픈은 범위로 읽히지 않게)
_H = f"[{_D}]"
_APART = rf"[\s|{_D}]*+"  # 빈칸 · 줄바꿈 · 표의 칸으로 갈라진 것도
_START, _END = rf"(?<![\d{_D}])", rf"(?![\d{_D}])"
_ALONE, _ENDS = rf"(?<!\d)(?<!\d{_H})", rf"(?!{_H}?\d)"  # 숫자가 바로, 또는 하이픈으로 이어지면 더 긴 문서 번호의 일부
_DATE = re.compile(rf"(?<!\d)20\d\d\s*{_H}\s*\d\d\s*{_H}\s*\d\d(?!\d)")
_REGIONS = "서울|부산|경기|강원|충북|충남|전북|전남|경북|경남|제주|대구|인천|광주|대전|울산"


class Written:
    """적힌 글. 빈칸과 칸을 뺀 글에서 찾았으면 `places` 가 그 글자마다 적힌 글의 자리."""

    def __init__(self, text: str, places: Sequence[int] | None = None) -> None:
        self._text, self._places, self._columns = text, places, ColumnNames(text)

    def _at(self, i: int) -> int:
        return i if self._places is None else self._places[i]

    def column(self, m: re.Match) -> Column:
        """번호가 시작하는 열."""
        return self._columns.of(self._at(m.start()))

    def has_date(self, m: re.Match) -> bool:
        """있는 날짜가 따로 적혀 있음. `352012-01-123456` 처럼 숫자가 이어진 것은 날짜가 아님."""
        dates = _DATE.finditer(self._text, self._at(m.start()), self._at(m.end() - 1) + 1)
        return any(_is_time(_digits(date[0]), "%Y%m%d") for date in dates)


type _Told = Callable[[re.Match, Written], bool]


class _Shape(NamedTuple):
    pattern: re.Pattern
    score: Callable[[re.Match, Written], float]  # 0 이면 아님


class Span(NamedTuple):
    start: int
    end: int
    score: float


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _before(m: re.Match) -> str:
    """번호 앞의 글. 벌어진 글자(`계 좌 번 호`)는 붙이고, 그 말의 가운데가 잘리면 앞으로 한 번 더 그만큼까지 봄."""
    text = m.string[max(0, m.start() - 2 * CONTEXT_CHARS):m.start()]
    cut = max(0, len(text) - CONTEXT_CHARS)
    return closed_up(text[next((word.start() for word in APART.finditer(text) if word.start() < cut < word.end()), cut):])


def _after(m: re.Match) -> str:
    text = m.string[m.end():m.end() + 2 * CONTEXT_CHARS]
    cut = CONTEXT_CHARS
    return closed_up(text[:next((word.end() for word in APART.finditer(text) if word.start() < cut < word.end()), cut)])


def _near(words: str) -> _Told:
    pattern = re.compile(words, re.I)
    return lambda m, written: any(map(pattern.search, (_before(m), _after(m)))) or pattern.search(written.column(m).words) is not None


def _called(words: str) -> _Told:
    """바로 앞의 말이나 열의 이름이 `<words> 번호` · `<words> 코드` 인지."""
    just_before, name = re.compile(rf"(?:{words})\s*(?:번호|코드)\s*[:：(]?\s*(?:\|[ \t]*)?$"), re.compile(rf"(?:{words})\s*(?:번호|코드)")
    return lambda m, written: (just_before.search(_before(m)) or name.search(written.column(m).name)) is not None


def _is_time(digits: str, shape: str) -> bool:
    try:
        datetime.strptime(digits, shape)
    except ValueError:
        return False
    return True


_is_companys = _called(r"법인\s*(?:등록)?")


def _registration(m: re.Match, written: Written) -> float:
    """월 · 일이 맞고(윤년의 2월 29일까지), 뒷자리가 모두 가려진 예시가 아니며, 꼴이 같은 법인등록번호도 아님."""
    front, back = m[1], m[2]
    if back[1:] == "******" or not _is_time(f"2000{front[2:]}", "%Y%m%d"):
        return 0
    if "주민" in _before(m) + written.column(m).name:  # `주민(법인)등록번호` 처럼 함께 적은 칸은 사람의 것일 수 있음
        return 0.85
    if _is_companys(m, written):
        return 0
    return 0.85 if _near_registration(m, written) else 0.5


def _luhn(m: re.Match) -> bool:
    total = 0
    for i, ch in enumerate(reversed(_digits(m[0]))):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


_near_registration, _near_card, _near_licence, _near_passport = _near("주민|외국인"), _near("카드"), _near("면허"), _near("여권|passport")
_near_bank, _near_phone = _near("계좌|예금주|입금|송금|은행|뱅크|농협|수협|신협|새마을금고|우체국"), _near("전화|연락처|휴대|핸드폰|모바일|phone|mobile")
_is_other_number = _called(r"(?:계약|주문|문서|접수|관리|품의|결재|사업자|송장|운송장|법인|품목|제품|상품|모델|부품|자산|장비|일련)\s*(?:등록)?")
_OFFICE_PHONE = re.compile(rf"0(?:2|[3-6]\d|70|80|50\d){_H}\d{{3,4}}{_H}\d{{4}}")
_MOBILE = re.compile(rf"01[016-9]{_H}?\d{{3,4}}{_H}?\d{{4}}")
_WON = re.compile(r"\d+[ \t]*원")  # 금액에는 하이픈이 없음


def _named(is_near: _Told, shape_only: float, with_name: float) -> Callable[[re.Match, Written], float]:
    """꼴만 맞을 때와 그 종류의 낱말이 곁에 있을 때의 점수. 다른 번호의 이름이 붙었으면 0."""
    def score(m: re.Match, written: Written) -> float:
        if _is_other_number(m, written):
            return 0
        return with_name if is_near(m, written) else shape_only
    return score


_card, _new_passport, _old_passport = _named(_near_card, 0.3, 1.0), _named(_near_passport, 0.1, 0.45), _named(_near_passport, 0.05, 0.4)
_account, _plain_account = _named(_near_bank, 0.05, 0.4), _named(_near_bank, 0.01, 0.4)


def _passport(m: re.Match, written: Written) -> float:
    """우리나라 여권의 첫 글자는 M · S · R · O · D 뿐이라, 그 밖의 것은 여권이라고 적혀 있을 때만. 뒤가 날짜인 것(`R20260101`)도."""
    is_new = not m[0][1:].isdigit()
    score = (_new_passport if is_new else _old_passport)(m, written)
    is_likely = m[0][0].upper() in "MSROD" and not _is_time(m[0][1:], "%Y%m%d")
    return score if is_likely or score >= 0.4 else 0


_COMPANY_NUMBER = re.compile(rf"\d{{3}}{_H}\d\d{_H}\d{{5}}|82{_H}.*")  # 사업자등록번호, 나라 번호를 붙인 전화


def _is_account(m: re.Match, written: Written) -> bool:
    if not 10 <= len(_digits(m[0])) <= 14:
        return False
    return not any((_is_time(m[0], "%Y%m%d%H%M%S"), written.has_date(m), _WON.match(m.string, m.start()), _OFFICE_PHONE.fullmatch(m[0]), _MOBILE.fullmatch(m[0])))


def _split_account(m: re.Match, written: Written) -> float:
    score = _account(m, written) if _is_account(m, written) else 0
    return score if score >= 0.4 or not _COMPANY_NUMBER.fullmatch(m[0]) else 0


_ACCOUNT = _Shape(re.compile(rf"{_START}\d+(?:{_H}\d+){{1,3}}{_END}"), _split_account)
_PLAIN_ACCOUNT = _Shape(re.compile(rf"{_START}\d{{10,14}}{_END}"), lambda m, written: _plain_account(m, written) if _is_account(m, written) else 0)
_GAP = rf"[{_D} ]"
_SHAPES: dict[str, tuple[_Shape, ...]] = {
    "resident_registration_number": (
        _Shape(re.compile(rf"(?<!\d)(\d{{6}})\s*{_H}\s*([1-8][\d*]{{6}})(?![\d*])"), _registration),
        _Shape(re.compile(rf"{_ALONE}(\d{{6}}){_APART}([1-8]\d{{6}}){_ENDS}"), _registration)),
    "driver_license_number": (
        _Shape(re.compile(rf"{_START}(?:1[1-9]|2[0-68]){_H}\d{{2}}{_H}\d{{6}}{_H}\d{{2}}{_END}"), _named(_near_licence, 0.05, 0.4)),
        _Shape(re.compile(rf"(?:{_REGIONS})\s?\d{{2}}{_H}\d{{6}}{_H}\d{{2}}{_END}"), _named(_near_licence, 0.4, 0.75))),
    "card_number": (
        _Shape(re.compile(rf"{_START}(?:\d{{4}}{_GAP}\d{{4}}{_GAP}\d{{4}}{_GAP}\d{{4}}|3[47]\d{{2}}{_GAP}\d{{6}}{_GAP}\d{{5}}){_END}"), lambda m, written: float(_luhn(m))),
        _Shape(re.compile(rf"{_START}(?:\d{{16}}|3[47]\d{{13}}){_END}"), lambda m, written: _card(m, written) if _luhn(m) else 0)),
    "account_number": (_ACCOUNT, _PLAIN_ACCOUNT),
    "passport_number": (_Shape(re.compile(r"(?<![A-Za-z0-9])[A-Z](?:\d{8}|\d{3}[A-Z]\d{4})(?![A-Za-z0-9])", re.I), _passport),),
    "phone_number": (_Shape(re.compile(rf"{_ALONE}(?:\+82[\s|.{_D}]*+\(?0?|\(?0)1[016-9]\)?[\s|.{_D}]*+\d{{3,4}}[\s|.{_D}]*+\d{{4}}{_ENDS}"), lambda m, written: 0.75 if _near_phone(m, written) else 0.4),),
}


def _spans(text: str, shapes: Iterable[_Shape], written: Written, least: float) -> Iterator[Span]:
    """꼴마다 점수가 `least` 부터인 것을 찾아 앞에서부터. 겹치면 앞의 것만."""
    at = 0
    for one in sorted(Span(*m.span(), score) for shape in shapes for m in shape.pattern.finditer(text) if (score := shape.score(m, written)) >= least):
        if one.start >= at:
            yield one
            at = one.end


def matches(text: str, kind: str, least: float) -> Iterable[Span]:
    return _spans(text, _SHAPES[kind], Written(text), least)


def matches_closed_up(text: str, kind: str, written: Written, least: float) -> Iterable[Span]:
    """빈칸과 칸의 줄을 뺀 글에서(`written` 은 빼기 앞의 글). 붙여 쓴 계좌번호는 이웃한 수가 이어진 것과 가를 수 없어 뺌."""
    return _spans(text, (shape for shape in _SHAPES[kind] if shape is not _PLAIN_ACCOUNT), written, least)
