"""본문 정제(W1-R4-03A 4.4)와 개인정보 마스킹(4.3, 경계 계약 5.5).

순서: 내용 해시(version_header.content_hash) → cleanse → mask_pii. 해시는 정제 전 본문으로 내고, 마스킹 규칙은 정제가
반각으로 바꾼 글자를 봅니다. 마스킹은 사내 문서·사규 빌더 경로만 씁니다(데이터 팩·법령은 하지 않음).
"""
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable

# --- 정제 ---

_HALFWIDTH = str.maketrans({**{chr(0xFF10 + i): str(i) for i in range(10)}, "－": "-", "（": "(", "）": ")"})
_TRAILING = re.compile(r"(?<![ \t])[ \t]+$", re.M)  # 이어진 공백의 처음에서만 찾음: 가운데마다 다시 찾으면 길이의 제곱만큼 걸림
_BLANK_RUN = re.compile(r"\n{4,}")  # 빈 줄 3개 이상


def _rewrite(text: str, spans: Iterable[tuple[int, int]], label: str, offsets: list[int] | None) -> str:
    parts = []
    positions = []
    prev = 0
    for start, end in spans:
        parts.extend((text[prev:start], label))
        if offsets is not None:
            positions.extend(offsets[prev:start])
            positions.extend([offsets[start]] * len(label))
        prev = end
    if not parts:
        return text
    if offsets is not None:
        offsets[:] = positions + offsets[prev:]
    return "".join(parts) + text[prev:]


def _comments(text: str) -> Iterable[tuple[int, int]]:
    """HTML 주석의 위치. 닫는 표시가 더 없으면 멈춤(여는 표시마다 끝까지 찾지 않게 정규식을 쓰지 않음)."""
    at = 0
    while (start := text.find("<!--", at)) >= 0 and (end := text.find("-->", start + 4)) >= 0:
        at = end + 3
        yield start, at


def _open_comments(text: str) -> str:
    """주석의 여닫는 표시를 같은 길이의 공백으로 바꿔 안의 글이 드러나게 함."""
    chars = list(text)
    for start, end in _comments(text):
        chars[start:start + 4], chars[end - 3:end] = "    ", "   "
    return "".join(chars).replace("<!--", "    ")


def _cleanse(text: str, offsets: list[int] | None = None) -> str:
    text = text.translate(_HALFWIDTH)  # 길이는 그대로
    text = _rewrite(text, _comments(text), "", offsets)
    for pattern, keep in ((_TRAILING, 0), (_BLANK_RUN, 3)):
        text = _rewrite(text, ((m.start() + keep, m.end()) for m in pattern.finditer(text)), "", offsets)
    return text


def cleanse(body: str) -> str:
    """NFC, 전각 숫자·하이픈·괄호 → 반각, HTML 주석 삭제, 줄 끝 공백 삭제, 빈 줄 3개 이상 → 2개.
    BOM·줄바꿈은 원본을 읽을 때 이미 맞춘 값을 받습니다(4.1)."""
    return _cleanse(unicodedata.normalize("NFC", body))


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
# 막을 종류의 기본값 출처(input_pii_policy 모델 기본값). 판정은 설정 값을 인자로 받음(정책 설정화 계획 1.1 C5)
PII_BLOCK = frozenset({"resident_registration_number", "passport_number", "driver_license_number",
                       "card_number", "account_number"})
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
_NOT_NAMES = frozenset([
    *"모든 각 해당 전체 일반 신입 정규 소속 담당 기존 경력 직급 동일 상위 하위".split(),
    *_TITLES.split("|"), *_SALARY_WORDS.pattern.split("|"), *"상한 하한 기준 평균 최저 최고 초임 직책별 직급별 직위별".split()])  # 급여 기준표의 말(15차 1절 1번)
# 직함 + 공백 + 이름(2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨). 이름은 성씨로 시작하는 2 ~ 3자, 뒤에 조사는 됨
_SURNAMES = ("김이박최정강조윤장임한오서신권황안송류전홍고문양손배백허유남심노하곽성차주우구민진지엄채원천방공현함변염여추도소석선설마길"
             "연위표명기반왕금옥육인맹제모나라탁국어은편용")
_LONG_SURNAMES = "남궁|황보|제갈|선우|독고|사공|서문"
_TITLED_NAME = re.compile(rf"(?:{_TITLES})(?=\s+((?:{_LONG_SURNAMES}|[{_SURNAMES}])[가-힣]{{1,2}})(?:[의은는이가을를께도와과]|에게|께서)?(?![가-힣]))")
# 성씨 글자로 시작하지만 직함 뒤에 흔한 말. `_NOT_NAMES` 에 더하지 않음: 이름 + 직함 판정까지 느슨해짐
# shortcut: 이 밖의 말("과장 기본 연봉")은 이름으로 보아 기준표 문장도 가림(연봉이 남는 쪽보다 더 가리는 쪽), 탐지 모델로 바꿀 때 함께 풂
_AFTER_TITLE = _NOT_NAMES | frozenset("이상 이하 이내 이외 이후 제외 전원 임금 성과급 지급 인상 한도 구간 기간 연간 기준표".split())
# 숫자는 금액이 아니어도 이어진 것을 한 번에 지나감(되짚거나 가운데에서 다시 찾지 않음). `원` 까지 맞은 것만 금액
_AMOUNT = re.compile(r"\d[\d,]*+(?:(?:\.\d++)?\s*+(?:(?:억|천만|백만|만|천)\s*+)?(원))?")
_SENTENCE_END = re.compile(r"(?<=[.!?])(\s+)")


def _has_titled_name(unit: str) -> bool:
    """직함 + 이름. `이상은` 처럼 말 + 조사로도 읽히면 이름으로 보지 않음."""
    return any(_AFTER_TITLE.isdisjoint((m[1], re.sub("[의은는이가을를도와과]$", "", m[1]))) for m in _TITLED_NAME.finditer(unit))


def _has_person(unit: str) -> bool:
    """사람을 가리키는 말: 씨·님·사번, 이름 + 직함, 직함 + 이름. 직함만 있는 급여 기준표(직급별 금액)는 사람이 아님."""
    return _HONORIFIC.search(unit) is not None or names_a_person(unit)


def names_a_person(unit: str) -> bool:
    """이름 + 직함이나 직함 + 이름."""
    if _has_titled_name(unit):
        return True
    return any(m[1] not in _NOT_NAMES for m in _NAMED_TITLE.finditer(unit))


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


def _salary_spans(text: str) -> Iterable[tuple[int, int]]:
    """한 문장(표는 한 행)에 급여 단어·사람을 가리키는 말이 함께 있으면 금액의 위치를 찾음."""
    offset = 0
    for line in text.split("\n"):
        units = [line] if line.lstrip().startswith("|") else _SENTENCE_END.split(line)
        yield from _unit_salary_spans(units, offset)
        offset += sum(map(len, units)) + 1


def _unit_salary_spans(units: list[str], offset: int) -> Iterable[tuple[int, int]]:
    """한 줄을 나눈 조각(짝수 자리가 문장, 홀수 자리가 문장 사이 공백) 중 급여 문장의 금액 위치."""
    for i, unit in enumerate(units):
        if i % 2 == 0 and _is_salary_sentence(unit):
            yield from ((offset + m.start(), offset + m.end()) for m in _AMOUNT.finditer(unit) if m[1])
        offset += len(unit)


def _is_salary_sentence(unit: str) -> bool:
    return _SALARY_WORDS.search(unit) is not None and _has_person(unit)


def _matches(text: str, kind: str) -> Iterable[tuple[int, int]]:
    if kind == "salary":
        return _salary_spans(text)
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


def _mask(body: str, wanted: set[str], offsets: list[int] | None = None,
          edits: list[tuple[int, int, str]] | None = None) -> tuple[str, dict[str, int]]:
    # 형식 문자(Cf)는 보이지 않아 번호 사이에 끼면 규칙을 빠져나감.
    body = _rewrite(body, ((i, i + 1) for i, ch in enumerate(body) if unicodedata.category(ch) == "Cf"), "", offsets)
    counts: dict[str, int] = {}
    for kind, label in LABELS.items():
        if kind not in wanted:
            continue
        spans = list(_matches(body, kind))
        if offsets is not None and edits is not None:
            edits.extend((offsets[start], offsets[end - 1] + 1, label) for start, end in spans)
        body = _rewrite(body, spans, label, offsets)
        counts[kind] = len(spans)
    return body, counts


def mask_pii(body: str, types: Iterable[str] = DEFAULT_PII_TYPES) -> tuple[str, dict[str, int]]:
    """(마스킹한 본문, 종류별 건수). LABELS 순서로 적용하고 이미 가린 번호를 뒤 규칙이 다시 잡지 않음."""
    wanted = set(types)
    if unknown := wanted - set(LABELS):
        raise ValueError(f"모르는 개인정보 종류: {sorted(unknown)}")
    return _mask(body, wanted)


def reason_pii(text: str, block: Collection[str]) -> tuple[str, list[str], list[str]]:
    """업로드 머리말·사유의 기존 정제 후 마스킹과 차단 분류. `block` 은 막을 종류(설정 `input_pii_policy.block_types`)."""
    masked, counts = mask_pii(cleanse(text))
    found = [kind for kind, n in counts.items() if n]
    return masked, [kind for kind in found if kind in block], [kind for kind in found if kind not in block]


def _merge_edits(edits: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """정제본에서 이어진 값은 중간 주석까지 가림. 두 탐지 결과가 겹치면 한 번만 치환."""
    merged: list[tuple[int, int, str]] = []
    for start, end, label in sorted(edits, key=lambda span: (span[0], -span[1])):
        if merged and start < merged[-1][1]:
            left, right, first = merged[-1]
            merged[-1] = (left, max(end, right), first)
        else:
            merged.append((start, end, label))
    return merged


def protect_pii(text: str, block: Collection[str]) -> tuple[str, list[str], bool]:
    """신고의 NFC 본문과 정제본을 검사하고, 원문에서 해당 구간만 가림. `block` 은 막을 종류(설정 `input_pii_policy.block_types`)."""
    masked = False
    while True:
        edits: list[tuple[int, int, str]] = []
        wanted = set(LABELS)
        offsets = list(range(len(text)))
        clean_offsets = offsets.copy()
        cleaned = _cleanse(text, clean_offsets)
        _, raw = _mask(text, wanted, offsets.copy(), edits)
        _, clean = _mask(cleaned, wanted, clean_offsets, edits)
        found = {kind for kind in LABELS if raw[kind] or clean[kind]}
        # 구분자의 '-'가 인접 번호를 끊지 않도록 닫히지 않은 시작 구분자도 공백으로 봄.
        if "<!--" in text:
            _, inner = _mask(_open_comments(text.translate(_HALFWIDTH)), wanted, offsets, edits)
            found.update(kind for kind in LABELS if inner[kind])
        blocked = [kind for kind in LABELS if kind in block and kind in found]
        if blocked or not edits:
            return text, blocked, masked

        for start, end, label in reversed(_merge_edits(edits)):
            text = text[:start] + label + text[end:]
        # 치환으로 문맥 거리가 줄어든 경우까지 확인. 매 회차 탐지된 숫자는 제거됨.
        masked = True
