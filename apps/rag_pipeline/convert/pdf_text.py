"""PDF 의 글자 → 줄과 칸의 글. 알 수 없는 글자, 겹쳐 찍은 글자, 옆으로 돌린 글자, 빈칸을 다룸."""
import re
import statistics
from bisect import bisect
from itertools import pairwise
from typing import Any

from pdfplumber.utils.text import chars_to_textmap

from rag_pipeline.convert.blocks import PRIVATE_USE, plain
from rag_pipeline.convert.pdf_lines import Line, join_cell

# 1단계에서 실물 PDF 로 정한 값. 회사 정책이 아니라 읽기의 정확도를 정하는 값
WORD_GAP, WIDE_GAP = 0.3, 0.5  # 글자 크기의 이만큼 벌어지면 빈칸. 0.25 는 한글과 숫자 사이(`제3항`)가 저절로 벌어지는 너비
SPACE_WIDTH = 0.4  # 글자 크기에서 빈칸의 폭이 넘지 않는 몫. 한글은 0.9 안팎
MARGIN_SHARE = 0.12  # 쪽의 위 · 아래에서 머리글이 놓이는 몫
UNKNOWN = "\ufffd"  # 알 수 없는 글자 자리에 남기는 표시
UNREADABLE = re.compile(rf"\(cid:\d+\)|[{PRIVATE_USE}{UNKNOWN}\x00-\x08\x0e-\x1f]")
_BULLET = re.compile(rf"\s*{UNKNOWN}\s*(?=[^\s{UNKNOWN}])")  # 줄 맨 앞의 하나
_AROUND = [(right, down) for right in (-1, 0, 1) for down in (-1, 0, 1)]


def is_blank(char: dict[str, Any]) -> bool:
    """빈칸. 빈칸 글자를 0 으로 적는 프로그램이 있음."""
    return char["width"] <= char["size"] * SPACE_WIDTH if char["text"] == "\x00" else char["text"].isspace()


def readable(chars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """읽을 글자만: 옆으로 돌린 글자는 거꾸로 실리므로 빼고(`pdf_checks.py` 가 알림), 겹쳐 찍은 것은 하나로."""
    kept, seen = [], {}
    for char in (char for char in chars if char["upright"]):
        if not is_blank(char) and _printed_before(char, seen):
            continue
        text = " " if is_blank(char) else UNKNOWN if UNREADABLE.fullmatch(char["text"]) else char["text"]
        kept.append({**char, "text": text})
    return _without_covered(kept)


def _without_covered(chars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """글자 위에 놓인 빈칸을 뺌. 문단의 첫 글자에 겹쳐 두는 프로그램이 있어 `소 비자는` 처럼 갈라짐."""
    rows: dict[int, list[tuple[float, float]]] = {}
    for char in chars:
        if not char["text"].isspace():
            rows.setdefault(round(char["top"]), []).append((char["x0"], char["x1"]))
    for row in rows.values():
        row.sort()
    return [char for char in chars if not char["text"].isspace() or not _covered(rows.get(round(char["top"]), []), (char["x0"] + char["x1"]) / 2)]


def _covered(row: list[tuple[float, float]], middle: float) -> bool:
    before = bisect(row, (middle, float("inf")))
    return before > 0 and middle < row[before - 1][1]


def _printed_before(char: dict[str, Any], seen: dict[tuple, list[tuple[float, float]]]) -> bool:
    """굵게 보이려고 같은 글자를 조금 비켜 다시 찍은 것인지: 폭과 높이의 절반 안에 같은 글자가 있음. 이웃한 같은 글자는 폭만큼 떨어져 있음."""
    size, x, y = max(char["size"], 1.0), char["x0"], char["top"]
    kind, column, row = (char["text"], round(size)), int(x * 2 / size), int(y * 2 / size)
    near = [place for right, down in _AROUND for place in seen.get((*kind, column + right, row + down), ())]
    if any(abs(x - left) < char["width"] / 2 and abs(y - top) < size / 2 for left, top in near):
        return True
    seen.setdefault((*kind, column, row), []).append((x, y))
    return False


def lines_of(chars: list[dict[str, Any]], height: float = 0.0) -> list[Line]:
    """`height`(쪽의 높이)를 주면 머리글이 놓이는 높이인지도 적음."""
    if not chars:
        return []
    spaces = [char for char in chars if char["text"].isspace()]
    lines = [_line(found, spaces, height) for found in chars_to_textmap(chars, x_tolerance_ratio=WIDE_GAP).extract_text_lines(strip=False)]
    return [line for line in lines if line.text]


def _line(found: dict[str, Any], spaces: list[dict[str, Any]], height: float) -> Line:
    size = statistics.median(char["size"] for char in found["chars"])
    own = [char for char in spaces if abs(char["top"] - found["top"]) < size / 2]
    text, gap = found["text"], _gap(found, own, size)
    if gap < WIDE_GAP:
        inside = [char for char in own if found["x0"] < char["x0"] < found["x1"]]
        text = " ".join(line["text"] for line in chars_to_textmap(found["chars"] + inside, x_tolerance_ratio=gap).extract_text_lines(strip=False))
    text = plain(text)
    space_after = text[-1:].isspace() or any(char["x0"] >= found["x1"] - 1 for char in own)
    margin = height * MARGIN_SHARE
    return Line(_BULLET.sub("- ", text, count=1).strip() if _BULLET.match(text) else text.strip(), found["x0"], found["x1"], found["top"], found["bottom"], size, space_after,
                in_margin=found["bottom"] < margin or found["top"] > height - margin > 0, bullet=bool(_BULLET.match(text)),
                main_size=statistics.mode(round(char["size"], 1) for char in found["chars"]))


def _gap(found: dict[str, Any], spaces: list[dict[str, Any]], size: float) -> float:
    """빈칸 글자 없이 벌어진 틈을 낱말 사이로 볼 너비. 빈칸 글자를 안 쓴 줄과 한 줄의 뒤쪽만 안 쓴 줄이 있고, 제목은 글자마다 벌려 적기도 함."""
    pairs = list(pairwise(sorted(found["chars"], key=lambda char: char["x0"])))
    open_ = [(right["x0"] - left["x1"]) / size for left, right in pairs if not any(left["x0"] < space["x0"] < right["x0"] for space in spaces)]
    if not open_:
        return WIDE_GAP
    narrow = WORD_GAP + min(sorted(open_)[len(open_) // 4], 0)  # 글자끼리 조금 겹치게 적은 줄은 그만큼 덜 벌어짐
    words = sum(gap >= narrow for gap in open_)
    if words * 2 > len(open_) > 1:
        return WIDE_GAP  # 글자마다 벌려 적은 제목
    return WIDE_GAP if len(open_) < len(pairs) and words == 1 else narrow  # 빈칸 글자를 쓴 줄에 하나뿐이면 글꼴이 바뀐 자리의 틈일 수 있음


def cell_text(chars: list[dict[str, Any]]) -> str:
    return join_cell([line.text for line in lines_of(chars)])
