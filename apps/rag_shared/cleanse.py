"""본문 정제(W1-R4-03A 4.4)와 개인정보 마스킹(4.3, 경계 계약 5.5).

순서: 내용 해시(version_header.content_hash) → cleanse → mask_pii. 해시는 정제 전 본문으로 내고, 마스킹 규칙은 정제가
반각으로 바꾼 글자를 봅니다. 마스킹은 사내 문서·사규 빌더 경로만 씁니다(데이터 팩·법령은 하지 않음).
"""
import re
import unicodedata
from collections.abc import Callable, Iterable

# --- 정제 ---

_HALFWIDTH = str.maketrans({**{chr(0xFF10 + i): str(i) for i in range(10)}, "－": "-", "（": "(", "）": ")"})
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_TRAILING = re.compile(r"[ \t]+$", re.M)
_BLANK_RUN = re.compile(r"\n{4,}")  # 빈 줄 3개 이상


def cleanse(body: str) -> str:
    """NFC, 전각 숫자·하이픈·괄호 → 반각, HTML 주석 삭제, 줄 끝 공백 삭제, 빈 줄 3개 이상 → 2개.
    BOM·줄바꿈은 원본을 읽을 때 이미 맞춘 값을 받습니다(4.1)."""
    text = unicodedata.normalize("NFC", body).translate(_HALFWIDTH)
    text = _TRAILING.sub("", _COMMENT.sub("", text))
    return _BLANK_RUN.sub("\n\n\n", text)


# --- 개인정보 마스킹 ---

LABELS = {  # 순서가 적용 순서: 묶음이 긴 번호부터(4.3)
    "resident_registration_number": "[주민번호]",  # 외국인등록번호 포함
    "driver_license_number": "[운전면허번호]",
    "card_number": "[카드번호]",
    "account_number": "[계좌번호]",
    "passport_number": "[여권번호]",
    "phone_number": "[연락처]",
    "salary": "[급여]",
}
DEFAULT_PII_TYPES = tuple(LABELS)
CONTEXT_CHARS = 20  # 계좌번호·여권번호의 문맥 단어를 찾는 앞쪽 글자 수

# 하이픈 모양 글자(‐ ‑ ‒ – — ― − ﹘ ﹣ －)도 구분자로 봄. 본문은 바꾸지 않고 찾기만 넓힘(보안 검토 2026-11-30)
_DASHES = "\\-\u2010-\u2015\u2212\ufe58\ufe63\uff0d"  # 문자 클래스 안에 넣는 글자들(앞의 \\- 는 ASCII 하이픈)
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
_SALARY_WORDS = re.compile("급여|연봉|월급|기본급|상여")
_HONORIFIC = re.compile(r"[가-힣A-Za-z]\s?(?:씨|님)(?:(?![가-힣])|(?=[의은는이가을를께도와과]))|사번")  # 뒤에 조사는 됨, "씨앗"은 아님
_TITLES = "사원|주임|대리|과장|차장|부장|팀장|실장|본부장|이사|상무|전무|사장|대표|선임|책임|수석"
_NAMED_TITLE = re.compile(rf"([가-힣]{{1,4}})\s+(?:{_TITLES})(?![가-힣]*급)")  # 이름 + 공백 + 직함. "과장급"은 아님
# ponytail: 직함 앞이 이름인지는 말 목록으로만 거름. 기준표가 이 목록 밖의 말을 쓰면 잘못 가림 → 사례가 나오면 목록에 더함
_NOT_NAMES = frozenset("모든 각 해당 전체 일반 신입 정규 소속 담당 기존 경력 직급 동일 상위 하위".split())
_AMOUNT = re.compile(r"\d[\d,]*(?:\.\d+)?\s*(?:억|천만|백만|만|천)?\s*원")
_SENTENCE_END = re.compile(r"(?<=[.!?])(\s+)")


def _has_person(unit: str) -> bool:
    """사람을 가리키는 말: 씨·님·사번, 또는 이름 + 직함. 직함만 있는 급여 기준표(직급별 금액)는 사람이 아님."""
    return _HONORIFIC.search(unit) is not None or any(m[1] not in _NOT_NAMES for m in _NAMED_TITLE.finditer(unit))


_always: Callable[[re.Match, str], bool] = lambda m, text: True


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def _sub(pattern: re.Pattern, text: str, label: str, keep: Callable[[re.Match, str], bool]) -> tuple[str, int]:
    """`keep(m, text)` 이 참인 것만 표시로 바꿈."""
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        if not keep(m, text):
            return m[0]
        count += 1
        return label
    return pattern.sub(repl, text), count


def _near(words: re.Pattern) -> Callable[[re.Match, str], bool]:
    return lambda m, text: words.search(text, max(0, m.start() - CONTEXT_CHARS), m.start()) is not None


def _account(m: re.Match, text: str) -> bool:
    return 10 <= sum(c.isdigit() for c in m[0]) <= 14 and _near(_ACCOUNT_WORDS)(m, text)


def _salary(text: str, label: str) -> tuple[str, int]:
    """한 문장(표는 한 행) 안에 급여 단어·사람을 가리키는 말이 함께 있으면 그 안의 금액만 가림."""
    count = 0
    out = []
    for line in text.split("\n"):
        units = [line] if line.lstrip().startswith("|") else _SENTENCE_END.split(line)
        for i, unit in enumerate(units):
            if i % 2 == 0 and _SALARY_WORDS.search(unit) and _has_person(unit):
                unit, n = _AMOUNT.subn(label, unit)
                count += n
            out.append(unit)
        out.append("\n")
    return "".join(out[:-1]), count


def mask_pii(body: str, types: Iterable[str] = DEFAULT_PII_TYPES) -> tuple[str, dict[str, int]]:
    """(마스킹한 본문, 종류별 건수). 원래 값은 어디에도 남기지 않음. `types` 순서와 관계없이 LABELS 순서로 적용하고,
    앞에서 가린 자리(표시)는 숫자가 없어 뒤 규칙이 다시 잡지 않음. 돌려주는 본문에는 형식 문자(Cf)가 없음."""
    wanted = set(types)
    if unknown := wanted - set(LABELS):
        raise ValueError(f"모르는 개인정보 종류: {sorted(unknown)}")
    rules: dict[str, Callable[[str, str], tuple[str, int]]] = {
        "resident_registration_number": lambda t, l: _sub(_RRN, t, l, lambda m, _: m[1][1:] != "******"),
        "driver_license_number": lambda t, l: _sub(_DRIVER, t, l, _always),
        "card_number": lambda t, l: _sub(_CARD, t, l, lambda m, _: _luhn(re.sub(r"\D", "", m[0]))),
        "account_number": lambda t, l: _sub(_ACCOUNT, t, l, _account),
        "passport_number": lambda t, l: _sub(_PASSPORT, t, l, _near(_PASSPORT_WORDS)),
        "phone_number": lambda t, l: _sub(_PHONE, t, l, _always),
        "salary": _salary,
    }
    # 형식 문자(폭 없는 공백·소프트 하이픈 등, 유니코드 Cf)는 보이지 않아 번호 사이에 끼면 규칙을 빠져나감 → 먼저 지움(보안 검토 2026-11-30)
    body = "".join(ch for ch in body if unicodedata.category(ch) != "Cf")
    counts: dict[str, int] = {}
    for kind, label in LABELS.items():
        if kind in wanted:
            body, counts[kind] = rules[kind](body, label)
    return body, counts
