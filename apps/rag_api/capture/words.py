"""읽은 줄을 돌려줄 글로 다듬고, 번호를 가리고, 오류 코드를 찾음."""
import re
import unicodedata
from collections.abc import Collection, Iterable

from rag_api.contracts.capture import ErrorCode
from rag_shared.cleanse import mask_pii

CODE_REST = 40  # 앞글자 뒤로 읽는 글자 수


def _plain(line: str) -> str:
    """이어진 공백은 하나로, 보이지 않는 글자(NUL · 짝 없는 서로게이트 등)는 뺌: 질문으로 다시 보낼 수 있는 글이어야 함."""
    text = unicodedata.normalize("NFKC", " ".join(line.split()))  # 전각 `ＥＲＲ－４０３` 도 찾고 가리게
    return "".join(filter(str.isprintable, text)).strip()


def shown_lines(read: Iterable[str], block: Collection[str]) -> list[str]:
    """`block` 은 회사가 막는 개인정보의 종류. 이번 질문은 개인정보 검사를 지나지 않으므로 여기서 가림.
    이름표와 번호가 다른 줄에 있어도 찾게 이어서 봄."""
    text = "\n".join(filter(None, (_plain(line) for part in read for line in part.splitlines())))
    masked, _ = mask_pii(text, block)
    return masked.split("\n") if masked else []


def _codes(prefixes: Iterable[str]) -> re.Pattern:
    """앞글자가 `-` · `_` 로 끝나면 뒤에 글자나 숫자, 아니면 숫자부터(`E` 가 `Employee` 를 잡지 않게). 긴 앞글자를 먼저 봄."""
    starts = (re.escape(p) + ("[A-Za-z0-9]" if p[-1] in "-_" else "[0-9]") for p in sorted(prefixes, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{'|'.join(starts)})[A-Za-z0-9_-]{{0,{CODE_REST}}}")


def error_codes(lines: list[str], prefixes: Collection[str]) -> list[ErrorCode]:
    """나온 차례대로, 같은 코드는 처음 나온 줄만."""
    if not prefixes:
        return []
    pattern, first = _codes(prefixes), {}
    for number, line in enumerate(lines):
        for found in pattern.finditer(line):
            first.setdefault(found[0].rstrip("-_"), number)
    return [ErrorCode(code=code, line=number) for code, number in first.items()]
