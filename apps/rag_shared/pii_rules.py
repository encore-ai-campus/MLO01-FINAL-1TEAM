"""개인정보로 볼 글의 꼴(W1-R4-03A 4.3, 경계 계약 5.5). 규칙이 있는 곳은 여기 하나이고, 찾는 순서와 자리는 `cleanse.find_pii`.

하나라도 걸리면 문서가 검수로 가므로, 다른 번호와 헷갈리는 꼴(여권 · 면허 · 계좌 · 붙여 쓴 카드)은 옆이나 그 번호가 든 표의 열 이름에 그 종류의 낱말이 있을 때만 봄.
유선 · 070 · 대표번호는 거래처의 것이라 찾지 않음.
"""
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime
from typing import NamedTuple

from rag_shared.column_names import Column, ColumnNames
from rag_shared.salary import salary_spans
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


type _Keep = Callable[[re.Match, Written], bool]


class _Shape(NamedTuple):
    pattern: re.Pattern
    keep: _Keep = lambda m, written: True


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


def _near(words: str) -> _Keep:
    pattern = re.compile(words, re.I)
    return lambda m, written: any(map(pattern.search, (_before(m), _after(m)))) or pattern.search(written.column(m).words) is not None


def _called(words: str) -> _Keep:
    """바로 앞의 말이나 열의 이름이 `<words> 번호` 인지."""
    just_before, name = re.compile(rf"(?:{words})\s*번호\s*[:：(]?\s*(?:\|[ \t]*)?$"), re.compile(rf"(?:{words})\s*번호")
    return lambda m, written: (just_before.search(_before(m)) or name.search(written.column(m).name)) is not None


def _is_time(digits: str, shape: str) -> bool:
    try:
        datetime.strptime(digits, shape)
    except ValueError:
        return False
    return True


_is_companys = _called(r"법인\s*(?:등록)?")


def _is_registration(m: re.Match, written: Written) -> bool:
    """월 · 일이 맞고(윤년의 2월 29일까지), 뒷자리가 모두 가려진 예시가 아니며, 꼴이 같은 법인등록번호도 아님."""
    front, back = m[1], m[2]
    if back[1:] == "******" or not _is_time(f"2000{front[2:]}", "%Y%m%d"):
        return False
    named = _before(m) + written.column(m).name
    return "주민" in named or not _is_companys(m, written)  # `주민(법인)등록번호` 처럼 함께 적은 칸은 사람의 것일 수 있음


def _luhn(m: re.Match, written: Written) -> bool:
    total = 0
    for i, ch in enumerate(reversed(_digits(m[0]))):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


_near_card, _near_bank = _near("카드"), _near("계좌|예금주|입금|송금|은행|뱅크|농협|수협|신협|새마을금고|우체국")
_is_other_number = _called(r"(?:계약|주문|문서|접수|관리|품의|결재|사업자|송장|운송장)\s*(?:등록)?")
_OFFICE_PHONE = re.compile(rf"0(?:2|[3-6]\d|70|80|50\d){_H}\d{{3,4}}{_H}\d{{4}}")
_MOBILE = re.compile(rf"01[016-9]{_H}?\d{{3,4}}{_H}?\d{{4}}")
_WON = re.compile(r"\d+[ \t]*원")  # 금액에는 하이픈이 없음


def _is_account(m: re.Match, written: Written) -> bool:
    if not 10 <= len(_digits(m[0])) <= 14:
        return False
    if any((_is_time(m[0], "%Y%m%d%H%M%S"), written.has_date(m), _WON.match(m.string, m.start()), _OFFICE_PHONE.fullmatch(m[0]), _MOBILE.fullmatch(m[0]))):
        return False
    return _near_bank(m, written) and not _is_other_number(m, written)


_ACCOUNT = _Shape(re.compile(rf"{_START}\d+(?:{_H}\d+){{1,3}}{_END}"), _is_account)
_PLAIN_ACCOUNT = _Shape(re.compile(rf"{_START}\d{{10,14}}{_END}"), _is_account)
_GAP = rf"[{_D} ]"
_SHAPES: dict[str, tuple[_Shape, ...]] = {
    "resident_registration_number": (
        _Shape(re.compile(rf"(?<!\d)(\d{{6}})\s*{_H}\s*([1-8][\d*]{{6}})(?![\d*])"), _is_registration),
        _Shape(re.compile(rf"{_ALONE}(\d{{6}}){_APART}([1-8]\d{{6}}){_ENDS}"), _is_registration)),
    "driver_license_number": (
        _Shape(re.compile(rf"{_START}(?:1[1-9]|2[0-68]){_H}\d{{2}}{_H}\d{{6}}{_H}\d{{2}}{_END}"), _near("면허")),
        _Shape(re.compile(rf"(?:{_REGIONS})\s?\d{{2}}{_H}\d{{6}}{_H}\d{{2}}{_END}"))),
    "card_number": (
        _Shape(re.compile(rf"{_START}(?:\d{{4}}{_GAP}\d{{4}}{_GAP}\d{{4}}{_GAP}\d{{4}}|3[47]\d{{2}}{_GAP}\d{{6}}{_GAP}\d{{5}}){_END}"), _luhn),
        _Shape(re.compile(rf"{_START}(?:\d{{16}}|3[47]\d{{13}}){_END}"), lambda m, written: _luhn(m, written) and _near_card(m, written))),
    "account_number": (_ACCOUNT, _PLAIN_ACCOUNT),
    "passport_number": (_Shape(re.compile(r"(?<![A-Za-z0-9])[MSROD](?:\d{8}|\d{3}[A-Z]\d{4})(?![A-Za-z0-9])", re.I), _near("여권|passport")),),  # 첫 글자는 우리나라 여권의 다섯뿐
    "phone_number": (_Shape(re.compile(rf"{_ALONE}(?:\+82[\s|.{_D}]*+\(?0?|\(?0)1[016-9]\)?[\s|.{_D}]*+\d{{3,4}}[\s|.{_D}]*+\d{{4}}{_ENDS}")),),
}


def _spans(text: str, shapes: Iterable[_Shape], written: Written) -> Iterator[tuple[int, int]]:
    """꼴마다 찾아 앞에서부터. 겹치면 앞의 것만."""
    at = 0
    for start, end in sorted(m.span() for shape in shapes for m in shape.pattern.finditer(text) if shape.keep(m, written)):
        if start >= at:
            yield start, end
            at = end


def matches(text: str, kind: str, titles: tuple[str, ...]) -> Iterable[tuple[int, int]]:
    if kind == "salary":
        return salary_spans(text, titles)
    return _spans(text, _SHAPES[kind], Written(text))


def matches_closed_up(text: str, kind: str, written: Written) -> Iterable[tuple[int, int]]:
    """빈칸과 칸의 줄을 뺀 글에서(`written` 은 빼기 앞의 글). 급여는 문장의 뜻으로 보아 빈칸을 빼면 판정할 수 없고, 붙여 쓴 계좌번호는 이웃한 수가 이어진 것과 가를 수 없어 뺌."""
    return () if kind == "salary" else _spans(text, (shape for shape in _SHAPES[kind] if shape is not _PLAIN_ACCOUNT), written)
