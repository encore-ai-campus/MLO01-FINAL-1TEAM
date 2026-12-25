"""변환기가 내는 글의 단위(문단 · 표 · 칸). 형식과 관계없이 같음."""
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field

IMAGE = "[그림]"
PRIVATE_USE = "\ue000-\uf8ff\U000f0000-\U0010fffd"  # 글꼴마다 모양이 달라 무슨 글자인지 알 수 없는 자리
_INVISIBLE = dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\u2060\ufeff"))
_PLAIN = {**_INVISIBLE, **dict.fromkeys(map(ord, "\u00a0\u2007\u202f\u2002\u2003\u2009\u3000"), " "),
          **dict.fromkeys(map(ord, "\u2010\u2011"), "-"), ord("\u2028"): "\n", ord("\u000b"): "\n"}


@dataclass(frozen=True)
class Block:
    """문단 하나(`text`) 또는 표 하나(`rows`, `text` 는 칸의 글을 한 번씩 이은 것). `toc` 는 원본이 차례라고 밝힌 줄, `number` 는 글 앞에 붙은 자동 번호,
    `quoted` 는 조문 표에서 푼 옆 칸의 글(제목 규칙을 쓰지 않음)."""
    text: str = ""
    rows: tuple[tuple[str, ...], ...] | None = None
    toc: bool = False
    number: str = ""
    quoted: bool = False

    @property
    def is_line(self) -> bool:
        """제목 · 차례의 규칙을 쓰는 보통 문단."""
        return self.rows is None and not self.quoted


@dataclass(frozen=True)
class Cell:
    row: int
    column: int
    rows: int
    columns: int
    blocks: list[Block]


@dataclass
class Inline:
    """읽고 있는 문단 하나: 글과, 문단 뒤에 놓을 것(글상자 · 표 · 각주)."""
    parts: list[str] = field(default_factory=list)
    later: list[Callable[[], list[Block]]] = field(default_factory=list)

    def finish(self, label: str = "", toc: bool = False) -> list[Block]:
        text = plain("".join(self.parts)).strip()
        blocks = [Block(label + text, toc=toc, number=label.strip())] if text else []
        for more in self.later:
            blocks += more()
        return blocks


def plain(text: str) -> str:
    """끊지 않는 하이픈과 빈칸은 보통 글자로, 보이지 않는 글자는 뺌. 나머지는 그대로."""
    return unicodedata.normalize("NFC", text).translate(_PLAIN)


def flat(blocks: list[Block]) -> str:
    """칸 하나에 넣을 한 줄짜리 글. 겹친 표는 칸을 되풀이하지 않은 글(`Block.text`)로 풀림."""
    return re.sub(r"\s+", " ", " ".join(block.text for block in blocks)).strip()
