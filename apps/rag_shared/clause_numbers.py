"""규정의 글을 줄(표의 한 줄 · 문장)로 나누고 숫자를 뽑아, 같은 일에 다른 숫자를 적은 두 줄을 찾음. 워커가 찾을 때와 화면이 보여 줄 때 같은 것을 씀.

모델을 부르지 않음. 규칙과 정규식은 사규 46건에서 잰 것 그대로라, 하나라도 바꾸면 다시 잼(그 자료에서 후보 14건 가운데 9건이 진짜, 읽어서 찾은 17건 가운데 8건을 놓침).
못 찾는 것: 숫자가 같고 결재자만 다른 충돌, 같은 일을 다른 말로 적은 충돌.
"""
import hashlib
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property

_UNITS = {"억": 10**8, "천만": 10**7, "백만": 10**6, "만": 10**4, "천": 10**3}
_N = r"(\d[\d,]*(?:\.\d+)?)"
_SPAN = r"(영업일|영업시간|시간|분(?!의)|초|일|주|개월|년)"
# 규정의 값이 아닌 숫자: 문서 번호 · 조 · 날짜와 연도 · 버전 · 등급과 단계 · 목록 번호
_NOT_VALUES = re.compile(r"`?(?:IT|EC|STD|LGL|PRJ|INC|ERR)-[A-Z0-9Y-]+`?|제\s?\d+조|\d{4}-\d\d-\d\d|\d{4}[년.]\s?(?:\d+월\s?\d+일)?|v\d+(?:\.\d+)?"
                         r"|(?:SEV|Tier|TLS)\s?\d[\d~·. /]*|\d+단계|\d+\.\s")


def _number(text: str) -> float:
    return float(text.replace(",", ""))


def _won(m: re.Match) -> float:
    return _number(m[1]) * _UNITS.get(m[2], 1)


def _first(m: re.Match) -> float:
    return _number(m[1])


def _with_unit(m: re.Match) -> tuple[float, str]:
    return _number(m[1]), m[2]


# 앞의 것부터. 읽은 자리는 비워 다른 종류로 다시 읽지 않음
_KINDS = [(kind, re.compile(pattern), value) for kind, pattern, value in (
    ("금액", _N + r"\s?(억|천만|백만|만|천)?\s?원", _won),
    ("금액", _N + r"\s?(억|천만|백만|만)(?![가-힣])", _won),  # `100만~300만 원` 의 앞쪽
    ("금액", r"USD\s?" + _N, lambda m: ("USD", _number(m[1]))),
    ("비율", _N + r"\s?%", _first),
    ("비율", r"100분의\s?" + _N, _first),
    ("시각", r"(\d{1,2}):(\d\d)", lambda m: int(m[1]) * 60 + int(m[2])),
    ("시각", r"(?<!\d)(\d{1,2})시(?!간)", lambda m: int(m[1]) * 60),
    ("날짜", r"(?:매월|익월|다음 달)(?:\(익월\))?\s?" + _N + r"\s?(영업일|일)", _with_unit),
    ("기한", _N + r"(?=\s?~\s?\d[\d,.]*\s?" + _SPAN + ")", _with_unit),  # `7~10영업일` 의 앞쪽
    ("기한", _N + r"\s?" + _SPAN, _with_unit),
    ("횟수", _N + r"\s?회", _first),
)]


def numbers(text: str) -> dict[str, set]:
    """글이 말하는 값: 종류 → 값들."""
    left, found = _NOT_VALUES.sub(" ", text.replace("**", "").replace("`", "")), {}
    for kind, pattern, value in _KINDS:
        if values := {value(m) for m in pattern.finditer(left)}:
            found.setdefault(kind, set()).update(values)
            left = pattern.sub(lambda m: " " * len(m[0]), left)
    return found


@dataclass(frozen=True)
class Line:
    text: str
    head: str = ""  # 표의 줄이면 그 표의 머리글

    @cached_property
    def values(self) -> dict[str, set]:
        return numbers(self.text)

    @property
    def sha256(self) -> str:
        """이 줄이 그대로인지. 표의 머리글이 바뀌면 숫자의 뜻도 바뀌므로 함께 셈."""
        return hashlib.sha256(f"{self.head}\n{self.text}".encode()).hexdigest()

    @cached_property
    def grams(self) -> Counter:
        """숫자를 뺀 글자 두 개씩."""
        words = re.sub(r"[^가-힣A-Za-z]+", " ", _NOT_VALUES.sub(" ", f"{self.text} {self.head}")).split()
        return Counter(w[i:i + 2] for w in words for i in range(max(1, len(w) - 1)))

    def differs_from(self, other: "Line") -> list[str]:
        """둘 다 말하는데 겹치는 값이 하나도 없는 종류."""
        return sorted(kind for kind in self.values.keys() & other.values.keys() if not self.values[kind] & other.values[kind])


def lines_of(text: str) -> list[Line]:
    """청크의 글 → 표의 줄(머리글을 붙임)과 문장."""
    lines, head = [], None
    for raw in text.split("\n"):
        raw = raw.strip()
        if not raw.startswith("|"):
            head = None
            lines += [Line(sentence) for sentence in re.split(r"(?<=다\.)\s*|(?<=\))\.\s", raw) if sentence and sentence.strip()]
        elif head is None:
            head = raw
        elif not re.fullmatch(r"[|:\- ]+", raw):
            lines.append(Line(raw, head))
    return lines


@dataclass(frozen=True)
class Weights:
    """드문 글자에 주는 무게: 회사의 사규 전체에서 글자마다 든 줄의 수. 비어 있으면 모두 같은 무게."""
    lines: int = 0
    seen: Mapping[str, int] = field(default_factory=dict)

    @classmethod
    def of(cls, texts: Iterable[str]) -> "Weights":
        count, seen = 0, Counter()
        for text in texts:
            for line in lines_of(text):
                count += 1
                seen.update(line.grams.keys())
        return cls(count, seen)

    def vector(self, line: Line) -> dict[str, float]:
        """길이가 1 인 벡터. 둘의 곱을 더한 것이 닮음."""
        rare = {gram: math.log(self.lines / self.seen.get(gram, 1)) if self.lines else 1.0 for gram in line.grams}
        raw = {gram: (1 + math.log(count)) * rare[gram] for gram, count in line.grams.items()}
        length = math.sqrt(sum(x * x for x in raw.values())) or 1.0
        return {gram: x / length for gram, x in raw.items()}


def likeness(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    return sum(x * b.get(gram, 0.0) for gram, x in a.items())
