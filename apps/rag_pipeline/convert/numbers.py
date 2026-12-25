"""자동 번호의 숫자 모양. Word 와 한글이 쓰는 이름을 함께 앎."""
from collections.abc import Callable

_GANADA = "가나다라마바사아자차카타파하"
_JAMO = "ㄱㄴㄷㄹㅁㅂㅅㅇㅈㅊㅋㅌㅍㅎ"
_HANJA = "一二三四五六七八九"
_HANGUL = "일이삼사오육칠팔구"
_ROMAN = ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"))


def _roman(n: int) -> str:
    out = ""
    for value, sign in _ROMAN:
        out += sign * (n // value)
        n %= value
    return out


def _repeat(letters: str) -> Callable[[int], str]:
    """끝까지 가면 겹쳐 씀: z 다음은 aa."""
    return lambda n: letters[(n - 1) % len(letters)] * ((n - 1) // len(letters) + 1)


def _circled(n: int) -> str:
    return chr(0x2460 + n - 1) if n <= 20 else chr(0x3251 + n - 21) if n <= 35 else f"({n})"


def _counted(digits: str, tens: str) -> Callable[[int], str]:
    """1 ~ 99 를 읽는 글자로: 十二 · 십이."""
    def shown(n: int) -> str:
        if n > 99:
            return str(n)
        ten, one = divmod(n, 10)
        return ("" if ten == 0 else tens if ten == 1 else digits[ten - 1] + tens) + (digits[one - 1] if one else "")
    return shown


_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_SHAPES: dict[str, Callable[[int], str]] = {
    **dict.fromkeys(("decimal", "DIGIT", "decimalHalfWidth", "decimalFullWidth"), str), "decimalZero": lambda n: f"{n:02d}", "numberInDash": lambda n: f"- {n} -",
    **dict.fromkeys(("upperRoman", "ROMAN_CAPITAL"), _roman), **dict.fromkeys(("lowerRoman", "ROMAN_SMALL"), lambda n: _roman(n).lower()),
    **dict.fromkeys(("upperLetter", "LATIN_CAPITAL"), _repeat(_ALPHABET)), **dict.fromkeys(("lowerLetter", "LATIN_SMALL"), _repeat(_ALPHABET.lower())),
    **dict.fromkeys(("ganada", "HANGUL_SYLLABLE"), _repeat(_GANADA)), **dict.fromkeys(("chosung", "HANGUL_JAMO"), _repeat(_JAMO)),
    **dict.fromkeys(("decimalEnclosedCircle", "decimalEnclosedCircleChinese", "CIRCLED_DIGIT"), _circled),
    **dict.fromkeys(("koreanDigital", "koreanCounting", "koreanLegal", "HANGUL_PHONETIC"), _counted(_HANGUL, "십")),
    **dict.fromkeys(("koreanDigital2", "chineseCounting", "ideographDigital", "IDEOGRAPH"), _counted(_HANJA, "十")),
    **dict.fromkeys(("CIRCLED_HANGUL_SYLLABLE",), lambda n: chr(0x326E + n - 1) if n <= 14 else str(n)),
    **dict.fromkeys(("CIRCLED_LATIN_SMALL",), lambda n: chr(0x24D0 + n - 1) if n <= 26 else str(n)),
    **dict.fromkeys(("CIRCLED_LATIN_CAPITAL",), lambda n: chr(0x24B6 + n - 1) if n <= 26 else str(n)),
}


def shape(n: int, name: str) -> str | None:
    """모르는 모양이면 None. 0 이하와 지나치게 큰 수는 숫자 그대로."""
    if name not in _SHAPES:
        return None
    return _SHAPES[name](n) if 0 < n < 1000 else str(n)


class Counter:
    """번호 정의 하나의 수준마다 센 값. 아직 안 쓴 수준은 들어 있지 않음."""

    def __init__(self, first: int = 0):
        self._first = first
        self.counts: dict[int, int] = {}

    def restart(self, level: int) -> None:
        self.counts = {k: v for k, v in self.counts.items() if k < level}

    def next(self, level: int, start: Callable[[int], int], keeps: Callable[[int], bool] = lambda lower: False) -> None:
        """`level` 을 하나 셈. 앞 수준이 안 나왔으면 시작 값으로 채우고, `keeps` 가 아닌 아래 수준은 다시 시작."""
        for upper in range(self._first, level):
            self.counts.setdefault(upper, start(upper))
        self.counts[level] = self.counts[level] + 1 if level in self.counts else start(level)
        self.counts = {k: v for k, v in self.counts.items() if k <= level or keeps(k)}
