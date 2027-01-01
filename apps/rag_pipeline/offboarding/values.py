"""퇴사자 폐기: 글에서 값을 찾고 가리기. DB 와 저장소를 모름."""
import hashlib
import re
from collections.abc import Collection, Iterable
from datetime import datetime
from functools import cache

from rag_shared.version_header import body_of, header_or_empty, render_header

MARK = "[퇴사자정보폐기]"  # 16차 245줄
HEADER_TEXTS = ("title", "chapter_id", "chapter_name", "source_org", "source_url")  # 판 머리말의 칸 가운데 사람이 쓴 글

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
# 줄이 나뉜 이메일(PDF 는 `kim@ example.com` 이 됨). 지우는 것은 빈칸 하나까지이고, 나뉜 한쪽만으로 이메일이 되거나(`lee kim@…`) 앞뒤 줄까지 이으면
# 남의 이메일이 되는 자리(`lee.` 다음 줄 `kim@…`, `kim@example.com` 다음 줄 `.kr`)는 지우지 않고 모른다고 함. 모르는 쪽은 빈칸 여럿 · `<br>` · 줄 끝 붙임표까지
_GAP = rf"(?:\s{_BETWEEN})?"
_BREAKS = r"(?:\s|<br\s*/?>|[\\\u00ad\u200b-\u200d\u2060\ufeff])"
_ANY_GAP = rf"(?:-(?={_BREAKS}))?{_BREAKS}*"
_JOINED_BEFORE = re.compile(rf"[A-Za-z0-9]{_JOINS}{_BREAKS}+\Z", re.I)
_LOOK_BACK = 64  # 앞줄의 끝을 보는 글자 수
_AFTER_EMAIL = (rf"{_AFTER}(?!{_BREAKS}+[.-][A-Za-z0-9])(?!-{_BREAKS}+[A-Za-z0-9])"
                rf"(?!{_BREAKS}+(?-i:[a-z])(?![A-Za-z0-9]))(?!\.{_BREAKS}+(?-i:[a-z]{{2}}|[A-Z]{{2}})(?![A-Za-z0-9]))")
# 찾기 앞에 거름: 사이에 낄 수 있는 것과 글자의 모양을 모두 걷어 낸 글에 값이 없으면 어떤 꼴로도 없음
_DROPPED = re.compile(r"<br\s*/?>|[\\\u00ad\u200b-\u200d\u2060\ufeff\s-]+", re.I)
_SAME_LETTER = {0x130: "i", 0x131: "i", 0x17F: "s", 0x212A: "k"}  # `re.I` 가 같게 보는 글자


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
    """이메일의 `at` 앞에서 줄이 나뉘어도 그 사람의 것인지. `@` 앞에서 나뉘면 앞의 낱말과 도메인만 적은 글일 수 있음(`앞자리는 kim @example.com`)."""
    return value.index("@") < at and re.search(r"@.*\.[^.]{2,}$", value[:at]) is None


def _pattern(value: str, *, anywhere: bool = False) -> str:
    """`anywhere` 는 남의 이메일일 수도 있는 자리까지."""
    chars = [_AT if c == "@" else re.escape(c) for c in value]
    if "@" not in value:
        return _BEFORE + _BETWEEN.join(chars) + _AFTER
    if anywhere:
        return _BEFORE + _ANY_GAP.join(chars) + _AFTER
    gaps = [_BETWEEN + (_GAP if _splits_safely(value, at) else "") for at in range(1, len(value))]
    return _BEFORE + "".join(char + gap for char, gap in zip(chars, [*gaps, ""], strict=True)) + _AFTER_EMAIL


@cache
def _surely(values: tuple[str, ...]) -> re.Pattern:
    return re.compile("|".join(map(_pattern, values)), re.I)


@cache
def _maybe(value: str) -> re.Pattern:
    return re.compile(_pattern(value, anywhere=True), re.I)


def _squeezed(text: str) -> str:
    return _DROPPED.sub("", text.translate(_SAME_LETTER).lower().replace("%40", "@").replace("&#64;", "@"))


def _matches(values: tuple[str, ...], text: str) -> Iterable[re.Match]:
    for match in _surely(values).finditer(text) if values else ():
        joined = _JOINED_BEFORE.search(text, max(0, match.start() - _LOOK_BACK), match.start())
        if not (joined and re.search(_AT, match[0])):
            yield match


class Finder:
    """값들을 한 번에 찾음. `repr` 에 값을 내지 않음."""

    def __init__(self, values: Collection[str]) -> None:
        self._values = [(value, _squeezed(value)) for value in sorted(values, key=lambda v: (-len(v), v))]  # 한 값이 다른 값의 앞부분일 때 긴 것부터

    def _present(self, text: str) -> tuple[str, ...]:
        squeezed = _squeezed(text)
        return tuple(value for value, short in self._values if short in squeezed)

    def redact(self, text: str) -> str:
        flat = text.translate(_WIDE)
        parts, end = [], 0
        for match in _matches(self._present(flat), flat):
            parts += (text[end:match.start()], MARK)
            end = match.end()
        return "".join((*parts, text[end:]))

    def values(self, *texts: str | None) -> set[str]:
        """글에 있는 값."""
        flat = [text.translate(_WIDE) for text in texts if text]
        return {value for text in flat for value in self._present(text) if any(_matches((value,), text))}

    def found(self, *texts: str | None) -> bool:
        return bool(self.values(*texts))

    def unsure(self, *texts: str | None) -> set[str]:
        """가린 뒤에도 남은, 찾는 이메일인지 남의 이메일인지 모르는 값."""
        left = [self.redact(text).translate(_WIDE) for text in texts if text]
        return {value for text in left for value in self._present(text) if "@" in value and _maybe(value).search(text)}

    def redact_version(self, raw: str) -> str:
        """판의 글. 머리말은 값으로 읽어 가린 뒤 다시 씀: 글자만 바꾸면 머리말이 깨짐(경계 계약 5.5)."""
        head, body = header_or_empty(raw), body_of(raw)
        if not head:  # 머리말이 없거나 이미 읽을 수 없음
            return self.redact(raw)
        changed = {key: self.redact(head[key]) for key in HEADER_TEXTS if self.found(_text(head.get(key)))}
        terms = [str(term) for term in head.get("glossary_terms") or ()]
        if self.found(*terms):
            changed["glossary_terms"] = [self.redact(term) for term in terms]
        header = render_header(head | changed) if changed else raw[:len(raw) - len(body)]
        return header + self.redact(body)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def redacted_hash(raw: str) -> str:
    """가린 판의 `content_hash`. 어느 원본의 해시와도 같지 않아, 같은 원본을 다시 올리면 새 판이 됨."""
    return hashlib.sha256(raw.encode()).hexdigest()
