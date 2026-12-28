"""읽은 글과 표를 돌려줄 줄로 다듬고(회사가 켰으면 개인정보도 가림), 오류 코드를 찾음."""
import re
import unicodedata
from collections.abc import Collection, Iterable, Iterator
from itertools import groupby

from rag_api.contracts.capture import ErrorCode
from rag_api.shared.question_pii import without_pii
from rag_shared.pii_rules import DASHES
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.text_reading import Block, Text

CODE_REST = 40  # 앞글자 뒤로 읽는 글자 수
# 전각 ASCII 와 하이픈 꼴만 바꿔 `ＥＲＲ－４０３` · `ERR–403` 도 찾고 가림. NFKC 는 `ㆍ` · `10²` · `①` 까지 바꿔 쓰지 않음
_ASCII = {full: full - 0xFEE0 for full in range(0xFF01, 0xFF5F)} | dict.fromkeys(map(ord, DASHES), "-")

# 읽는 프로그램이 서로 헷갈리는 글자. 읽은 글은 바꾸지 않고 찾을 때만 같게 봄
_ALIKE = {letter: f"[{same}]" for same in ("0O", "1Il", "5S", "8B") for letter in same}
_NUMBER = "[OIlSB]*[0-9]"  # 숫자 앞의 몇 자가 글자로 읽혔어도


def as_lines(blocks: Iterable[Block]) -> Iterator[str]:
    """표는 한 행을 한 줄로."""
    for block in blocks:
        if isinstance(block, Text):
            yield block.text
        else:
            yield from (" | ".join(cell.text for cell in row if cell.text) for _, row in groupby(block.cells, key=lambda cell: cell.row))


def _plain(line: str) -> str:
    """이어진 공백은 하나로, 보이지 않는 글자(NUL · 짝 없는 서로게이트 등)는 뺌: 질문으로 다시 보낼 수 있는 글이어야 함."""
    text = unicodedata.normalize("NFC", " ".join(line.split())).translate(_ASCII)
    return "".join(filter(str.isprintable, text)).strip()


def shown_lines(read: Iterable[str], policy: InputPiiPolicy, trace_id: str) -> list[str]:
    """뽑은 글은 그대로 질문이 되므로 개인정보도 질문과 같은 값(설정 `input_pii_policy.questions`)을 따름: `off`(기본)면 읽은 그대로, `mask` 면 모든 종류를 가림.
    이름표와 번호가 다른 줄에 있어도 찾게 이어서 봄."""
    text = "\n".join(filter(None, (_plain(line) for part in read for line in part.splitlines())))
    shown = without_pii(text, policy, trace_id)
    return shown.split("\n") if shown else []


def _codes(prefixes: Iterable[str]) -> re.Pattern:
    """앞글자가 `-` · `_` 로 끝나면 뒤에 글자나 숫자, 아니면 숫자부터(`E` 가 `Employee` 를 잡지 않게).
    글자가 하나도 없이 읽힌 앞글자(`S` → `5`)는 금액 · 날짜와 가를 수 없어 찾지 않음."""
    starts = (rf"(?=[0-9_-]{{0,{len(p) - 1}}}[A-Za-z])" + "".join(_ALIKE.get(letter, letter) for letter in p) + ("[A-Za-z0-9]" if p[-1] in "-_" else _NUMBER)
              for p in prefixes)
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
