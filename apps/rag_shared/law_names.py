"""사규 본문에서 법령을 찾는 규칙(순수 함수, 모델 없음). 이름은 저장된 법령의 제목과 법제처의 공식 약칭."""
import re
from collections.abc import Iterable, Mapping

Reference = tuple[str, str | None]  # (법령 번호, 조문 `제61조의2`). 조문이 없으면 법 전체

_DOTS = str.maketrans(dict.fromkeys("ㆍ・‧․•∙⋅", "·"))
_ARTICLE = r"제\s*\d+\s*조(?:\s*의\s*\d+)?"
_BELOW = r"(?:\s*\([^()\n]*\))?(?:\s*제\s*\d+\s*(?:항|호))*"  # 조문 뒤의 제목 · 항 · 호
_AND = r"\s*(?:,|·|및|또는|과|와)\s*"
_LISTED = re.compile(rf"[」』》〉]?(?:\s*\([^()\n]*\))?\s*({_ARTICLE}{_BELOW}(?:{_AND}{_ARTICLE}{_BELOW})*)(\s*(?:부터|내지|~|∼|～|-|–))?")
_NUMBER = re.compile(r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?")


def _key(name: str) -> str:
    return "".join(name.translate(_DOTS).split())


class LawNames:
    """이름 → 법령 번호. 두 법이 같이 쓰는 이름은 어느 법인지 알 수 없어 쓰지 않음."""

    def __init__(self, titles: Iterable[tuple[str, str]], aliases: Mapping[str, str]) -> None:
        """`titles` 는 (법령 번호, 제목), `aliases` 는 법령 번호 → 공식 약칭. 약칭이 다른 법의 제목과 같으면 제목이 이김."""
        found: dict[str, set[str]] = {}
        for number, title in titles:
            found.setdefault(_key(title), set()).add(number)
        known, short = {number for numbers in found.values() for number in numbers}, {}
        for number, alias in aliases.items():
            if number in known and _key(alias) not in found:
                short.setdefault(_key(alias), set()).add(number)
        self._numbers = {name: numbers.pop() for name, numbers in (found | short).items() if name and len(numbers) == 1}
        names = "|".join(r"\s*".join(map(re.escape, name)) for name in sorted(self._numbers, key=len, reverse=True))
        # 앞 글자가 붙어 있으면 다른 말의 일부("보상법" 의 "상법"). 저장된 시행령은 긴 이름이라 먼저 맞고, 저장되지 않은 시행령 · 시행규칙 · 시행법은 잇지 않음
        self._pattern = re.compile(rf"(?<![가-힣A-Za-z0-9])(?:{names})(?!\s*시행(?:령|규칙|법))") if names else None

    def references(self, body: str) -> set[Reference]:
        """본문이 가리키는 (법령, 조문). 범위(`제60조부터 제62조까지`)는 법 전체로 봄: 적게 알리는 것보다 많이 알리는 쪽.
        shortcut: "같은 법" · "동법" 은 잇지 않음, 그렇게 쓰는 회사 문서가 나오면 바로 앞의 법으로 이음."""
        body, found = body.translate(_DOTS), set()
        for name in self._pattern.finditer(body) if self._pattern else ():
            number, listed = self._numbers[_key(name[0])], _LISTED.match(body, name.end())
            articles = [f"제{int(n)}조" + (f"의{int(sub)}" if sub else "") for n, sub in _NUMBER.findall(listed[1])] if listed and not listed[2] else [None]
            found.update((number, article) for article in articles)
        return found
