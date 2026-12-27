"""퇴사자 폐기: 글에서 값을 찾고 가리기. DB 와 저장소를 모름."""
import hashlib
import re
from collections.abc import Collection
from datetime import datetime

from rag_shared.version_header import body_of, header_or_empty, render_header

MARK = "[퇴사자정보폐기]"  # 16차 245줄
HEADER_TEXTS = ("title", "chapter_name", "source_org", "source_url")  # 판 머리말의 칸 가운데 사람이 쓴 글

# 지우면 되돌릴 수 없으므로 흔한 글과 겹칠 수 있는 값은 찾지 않음. 원문 없음(계획 2.3의 2)
MIN_CHARS = 5  # `A4` · `HR01` 처럼 짧은 것. 숫자뿐인 것의 자릿수는 회사 설정(`min_digits`)
EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")

_WIDE = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}  # 전각 영문 · 숫자 · 기호 → 반각. 길이는 그대로
_WIDE |= dict.fromkeys((*range(0x2010, 0x2016), 0x2212, 0xFE58, 0xFE63), "-")  # Word 가 저절로 바꾸는 붙임표
_BETWEEN = r"[\\\u00ad\u200b-\u200d\u2060\ufeff]*"  # 글자 사이에 있어도 같은 값: Markdown 의 `\`, 보이지 않는 글자
_AT = "(?:@|%40|&#64;)"
# 앞뒤로 영문 · 숫자가 이어지면 다른 사람의 이메일이나 다른 번호. 한글 조사는 이어져도 됨(`kim@example.com으로`)
_JOINS = r"[.@+%_-]"
_BEFORE = rf"(?<![A-Za-z0-9])(?<![A-Za-z0-9]{_JOINS})(?<![A-Za-z0-9]\\{_JOINS})"
_AFTER = rf"(?!\\?{_JOINS}?[A-Za-z0-9])"
# 줄이 나뉜 이메일(PDF 는 `kim@ example.com` 이 됨): 글자 사이의 빈칸 하나를 허용하되, 나뉜 한쪽만으로 온전한 이메일이 되는 자리와
# 앞뒤 줄의 글까지 이으면 남의 이메일이 되는 자리는 찾지 않음(`lee kim@…` · `lee.` 다음 줄 `kim@…` · `kim@example.com` 다음 줄 `.kr`)
_GAP = rf"(?:\s{_BETWEEN})?"
_BEFORE_EMAIL = rf"{_BEFORE}(?<![A-Za-z0-9]{_JOINS}\s)"
_AFTER_EMAIL = rf"{_AFTER}(?!\s\.[A-Za-z0-9])(?!\.\s(?-i:[a-z]{{2}})(?![A-Za-z0-9]))"


def _is_date(digits: str) -> bool:
    try:
        return 1900 <= datetime.strptime(digits, "%Y%m%d").year <= 2100
    except ValueError:
        return False


def is_certain(value: str, min_digits: int) -> bool:
    """이 값이 글에 있으면 그 사람의 것이라고 볼 수 있는지. 영문자가 없으면 문서 번호 · 전화 · 연월과 겹쳐(`2024-001`) 긴 숫자만 봄."""
    if not value.isascii():
        return False
    if "@" in value:
        return EMAIL.fullmatch(value) is not None
    if value.isdigit():
        return len(value) >= min_digits and not _is_date(value)
    if not any(c.isalpha() for c in value):
        return False
    return len(value) >= MIN_CHARS and any(c.isdigit() for c in value)


def _splits_safely(value: str, at: int) -> bool:
    """이메일의 `at` 앞에서 줄이 나뉘어도 앞쪽만 · 뒤쪽만으로는 이메일이 아닌지."""
    return value.index("@") <= at and re.search(r"@.*\.[^.]{2,}$", value[:at]) is None


def _pattern(value: str, *, anywhere: bool = False) -> str:
    """`anywhere` 는 남의 이메일일 수도 있는 자리의 빈칸까지."""
    chars = [_AT if c == "@" else re.escape(c) for c in value]
    if "@" not in value:
        return _BEFORE + _BETWEEN.join(chars) + _AFTER
    gaps = [_BETWEEN + (_GAP if anywhere or _splits_safely(value, at) else "") for at in range(1, len(value))]
    text = "".join(char + gap for char, gap in zip(chars, [*gaps, ""], strict=True))
    return _BEFORE + text + _AFTER if anywhere else _BEFORE_EMAIL + text + _AFTER_EMAIL


class Finder:
    """값들을 한 번에 찾음. `repr` 에 값을 내지 않음."""

    def __init__(self, values: Collection[str]) -> None:
        longest_first = sorted(values, key=lambda v: (-len(v), v))  # 한 값이 다른 값의 앞부분일 때
        emails = [value for value in longest_first if "@" in value]
        self._found = re.compile("|".join(map(_pattern, longest_first)), re.I) if values else None
        self._maybe = re.compile("|".join(_pattern(value, anywhere=True) for value in emails), re.I) if emails else None

    def redact(self, text: str) -> str:
        if self._found is None:
            return text
        parts, end = [], 0
        for match in self._found.finditer(text.translate(_WIDE)):
            parts += (text[end:match.start()], MARK)
            end = match.end()
        return "".join((*parts, text[end:]))

    def found(self, *texts: str | None) -> bool:
        return self._found is not None and any(self._found.search(text.translate(_WIDE)) for text in texts if text)

    def unsure(self, *texts: str | None) -> bool:
        """줄이 나뉘어, 찾는 이메일인지 남의 이메일인지 모르는 글이 있는지."""
        return self._maybe is not None and any(self._maybe.search(self.redact(text).translate(_WIDE)) for text in texts if text)

    def redact_version(self, raw: str) -> str:
        """판의 글. 머리말은 값으로 읽어 가린 뒤 다시 씀: 글자만 바꾸면 머리말이 깨짐(경계 계약 5.5)."""
        head, body = header_or_empty(raw), body_of(raw)
        if not head:  # 머리말이 없거나 이미 읽을 수 없음
            return self.redact(raw)
        changed = {key: self.redact(head[key]) for key in HEADER_TEXTS if self.found(_text(head.get(key)))}
        header = render_header(head | changed) if changed else raw[:len(raw) - len(body)]
        return header + self.redact(body)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def redacted_hash(raw: str) -> str:
    """가린 판의 `content_hash`. 어느 원본의 해시와도 같지 않아, 같은 원본을 다시 올리면 새 판이 됨."""
    return hashlib.sha256(raw.encode()).hexdigest()
