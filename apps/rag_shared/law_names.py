"""사규 본문에서 법령을 찾는 규칙(순수 함수, 모델 없음). 이름은 저장된 법령의 제목과 법제처의 공식 약칭."""
import re
from collections.abc import Iterable, Mapping

Reference = tuple[str, str | None]  # (법령 번호, 조문 `제61조의2`). 조문이 없으면 법 전체

_DOTS = str.maketrans(dict.fromkeys("ㆍ・‧․•∙⋅", "·"))
_GAP = r"[^\S\n]*"  # 줄을 넘지 않음: "관련 법령: 「근로기준법」" 다음 줄의 "제1조(목적)" 은 우리 규정의 조
_ARTICLE = r"제\s*\d+\s*조(?:\s*의\s*\d+)?"
_BELOW = r"(?:\s*\([^()\n]*\))?(?:\s*제\s*\d+\s*(?:항|호))*"  # 조문 뒤의 제목 · 항 · 호
_AND = r"\s*(?:,|·|및|또는|과|와)\s*"
_LISTED = re.compile(rf"[」』》〉]?(?:{_GAP}\([^()\n]*\))?{_GAP}({_ARTICLE}{_BELOW}(?:{_AND}{_ARTICLE}{_BELOW})*)(\s*(?:부터|내지|~|∼|～|-|–))?")
_NUMBER = re.compile(r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?")
_SAME_LAW = re.compile(r"(?<![가-힣A-Za-z0-9])(?:같은\s*법(?![인원칙정])|동\s*법(?![인원칙정])|법\s*제\s*\d+\s*조)")  # 앞에 적은 어느 법인지는 맞히지 않음
_OTHER_WORD = re.compile(r"인|정|무|률\s*사무소")  # "특허 법인" 처럼 다른 말의 앞부분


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
        """본문이 가리키는 (법령, 조문). 많이 알리는 쪽으로: 범위(`제60조부터 제62조까지`)는 법 전체, 본문에 "같은 법" · "동법" · "법 제N조" 가 있으면
        적은 조문이 다가 아니므로 모든 법에 법 전체를 더함."""
        body, found = body.translate(_DOTS), set()
        for name in self._pattern.finditer(body) if self._pattern else ():
            if not _is_other_word(name, body):
                found |= self._cited(name, body)
        return found | {(number, None) for number, _ in found} if _SAME_LAW.search(body) else found

    def _cited(self, name: re.Match, body: str) -> set[Reference]:
        number, listed = self._numbers[_key(name[0])], _LISTED.match(body, name.end())
        if listed is None or listed[2]:
            return {(number, None)}
        return {(number, f"제{int(n)}조" + (f"의{int(sub)}" if sub else "")) for n, sub in _NUMBER.findall(listed[1])}


def _is_other_word(name: re.Match, body: str) -> bool:
    """빈칸을 무시해 "특허 법인" 의 "특허 법" 이 법이 된 것. "개인정보 보호 법령" 처럼 뜻이 그 법인 것은 둠."""
    return re.search(r"\s법$", name[0]) is not None and _OTHER_WORD.match(body, name.end()) is not None
