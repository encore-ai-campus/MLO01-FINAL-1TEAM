"""개인정보로 볼 글의 꼴(W1-R4-03A 4.3, 경계 계약 5.5). 규칙이 있는 곳은 여기 하나이고, 찾는 순서와 자리는 `cleanse.find_pii`."""
import re
from collections.abc import Callable, Iterable

from rag_shared.salary import salary_spans

CONTEXT_CHARS = 20  # 계좌번호·여권번호의 문맥 단어를 찾는 앞쪽 글자 수

# 하이픈 모양 글자(‐ ‑ ‒ – — ― − ﹘ ﹣ －)도 구분자로 봄. 본문은 바꾸지 않고 찾기만 넓힘(보안 검토 2026-11-30)
DASHES = "-\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"
_DASHES = "\\" + DASHES  # 문자 클래스 안에 넣는 글자들(앞의 ASCII 하이픈은 범위로 읽히지 않게)
_H = f"[{_DASHES}]"
_RRN = re.compile(rf"(?<![0-9])\d{{2}}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\s*{_H}\s*([1-8][0-9*]{{6}})(?![0-9*])")
_DRIVER = re.compile(rf"(?<![\d{_DASHES}])\d{{2}}{_H}\d{{2}}{_H}\d{{6}}{_H}\d{{2}}(?![\d{_DASHES}])")
_CARD = re.compile(rf"(?<![\d{_DASHES}])\d{{4}}[{_DASHES} ]\d{{4}}[{_DASHES} ]\d{{4}}[{_DASHES} ]\d{{4}}(?![\d{_DASHES}])")
_ACCOUNT = re.compile(rf"(?<![\d{_DASHES}])\d+(?:{_H}\d+){{1,3}}(?![\d{_DASHES}])")
_ACCOUNT_WORDS = re.compile("계좌|입금|송금|예금주|은행")
_PASSPORT_WORDS = re.compile("여권")
_PASSPORT = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z]\d{8}|[A-Z]\d{3}[A-Z]\d{4})(?![A-Za-z0-9])")
_PHONE = re.compile(rf"(?<![\d{_DASHES}])(?:01[016-9]|02|0(?:3[1-9]|[45]\d|6[0-4])|070)[{_DASHES}. ]\d{{3,4}}[{_DASHES}. ]\d{{4}}"
                    rf"(?![\d{_DASHES}])")


_always: Callable[[re.Match, str], bool] = lambda m, text: True


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def _near(words: re.Pattern) -> Callable[[re.Match, str], bool]:
    return lambda m, text: words.search(text, max(0, m.start() - CONTEXT_CHARS), m.start()) is not None


def _account(m: re.Match, text: str) -> bool:
    return 10 <= sum(c.isdigit() for c in m[0]) <= 14 and _near(_ACCOUNT_WORDS)(m, text)


def matches(text: str, kind: str, titles: tuple[str, ...]) -> Iterable[tuple[int, int]]:
    if kind == "salary":
        return salary_spans(text, titles)
    rules = {
        "resident_registration_number": (_RRN, lambda m, _: m[1][1:] != "******"),
        "driver_license_number": (_DRIVER, _always),
        "card_number": (_CARD, lambda m, _: _luhn(re.sub(r"\D", "", m[0]))),
        "account_number": (_ACCOUNT, _account),
        "passport_number": (_PASSPORT, _near(_PASSPORT_WORDS)),
        "phone_number": (_PHONE, _always),
    }
    pattern, keep = rules[kind]
    return (m.span() for m in pattern.finditer(text) if keep(m, text))
