"""표에서 특정 사람의 급여 금액을 찾음(15차 회신 1절 1번의 `성명` · `사원명` 표, 2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨).

사람 이름표와 급여 이름표가 **한 표에 함께** 있을 때만 가림. 직급별 기준표(`직급 | 연봉`)에는 사람이 없어 그대로 남음.
이름표는 표 안 어느 줄에서든 찾음: 제목 줄이 표를 덮거나 머리가 두 줄인 급여 대장, 이름표와 값이 옆으로 놓인 계약서가 있음.
"""
# shortcut: `|` 로 그린 표만 봄(탭 · 쉼표 · HTML 표 · 목록, 표 밖의 제목 + 월별 열, 한글로 적은 금액은 남음), 급여를 찾는 모델을 넣을 때 함께 풂
import re
from collections.abc import Iterable, Sequence
from typing import NamedTuple

from rag_shared.person_names import LONG_SURNAMES, NOT_NAMES, SURNAMES, TITLES

_PERSON = re.compile(r".*성명|(?:성명|사원명)(?:[/·,]|및).*|사원명|성함|직원명|임직원명|사번|사원번호|직원번호")
_MAYBE_PERSON = frozenset("이름 담당자 직원 사원 임직원 근로자 대상자 수령인 수급자 name".split())  # 값이 사람 이름 모양일 때만 사람
_MAIN_HEAD = "구분"  # 옆 칸이 모두 사람 이름이면 사람마다 한 열인 표
_SURNAME = rf"(?:{LONG_SURNAMES}|[{SURNAMES}])"
_NAME = re.compile(rf"{_SURNAME}[가-힣○]{{1,2}}")
_NAME_TITLE = re.compile(rf"(?:({_SURNAME}[가-힣○]{{1,2}})[\s/·,]+|({_SURNAME}[가-힣○]{{2}}))(?:{TITLES})")
# 성씨 글자로 시작하는 다른 말: 정규직 · 지급액 · 지급률, 부서 이름
_NOT_A_NAME = re.compile(r"[직급액률]$|^(?:주니어|(?:인사|노무|정보|지원|기획|전산|전략|안전|구매|홍보)[팀부실]?)$")
_PAY = re.compile("급여|연봉|월급|기본급|상여|임금|성과급|수당|(?:수령|지급)금?액|인센티브|퇴직금|(?<!유지)(?<!하자)(?<!개)보수(?!교육|공사)|salary")
_LABEL_MAX = 12  # 이보다 길면 이름표가 아니라 문장
_LABEL_YEAR = re.compile(r"(?:19|20)\d\d(?:년도?)?")
_CELL_READ_MAX = 80  # 이보다 긴 칸은 이름표로 읽지 않음
_NOISE = re.compile(r"\[[^\]]*\]|\([^)]*\)|<[^>]*>|[\s*_`~\\]")  # 가린 자리 · 괄호 · 꾸밈
_SPLIT = re.compile(r"(?<!\\)\|")
_NONE = frozenset(("", "-", "없음", "협의", "해당없음", "별도협의"))  # 값이 없다는 칸: 옆의 급여 값이 이어짐
# 앞의 것(날짜 · 등급 · 작은 수 + 단위)은 금액이 아님. 숫자는 한 번에 지나감(되짚지 않음)
_FIGURE = re.compile(
    r"(?P<other>(?:19|20)\d\d(?:\s*년|\s*[-./]\s*\d{1,2}(?:\s*[-./]\s*\d{1,2})?(?![\d,]))|[A-Za-z]-?\d{1,2}(?![\d,.])"
    r"|(?<!\d)\d{1,3}(?:\.\d+)?\s*(?:[일월%년회차]|호봉|명|개월|시간|등급|급(?!여)))"
    r"|\d[\d,]*+(?:\.\d++)?(?:\s*+[십백천만억]++)?(?P<won>\s*+원)?")
_VALUE = re.compile(r"(?:[연월약총금\W]|세전|세후|원|[십백천만억])*+")


class _Cell(NamedTuple):
    start: int
    text: str
    label: str  # 꾸밈을 뗀 글. `이름표: 값` 이면 앞의 것


def salary_table_spans(text: str) -> Iterable[tuple[int, int]]:
    """`|` 가 든 줄이 이어진 묶음을 표 하나로 봄."""
    block: list[list[_Cell]] = []
    offset = 0
    for line in text.split("\n"):
        if "|" in line:
            block.append(_cells(line, offset))
        elif block:
            yield from _block_spans(block)
            block = []
        offset += len(line) + 1
    if block:
        yield from _block_spans(block)


def _cells(line: str, offset: int) -> list[_Cell]:
    cells, start = [], 0
    for end in (*(m.start() for m in _SPLIT.finditer(line)), len(line)):
        text = line[start:end]
        cells.append(_Cell(offset + start, text, _label(text)))
        start = end + 1
    return cells[1:] if not line[:len(cells[0].text)].strip() else cells


def _label(text: str) -> str:
    if len(text) > _CELL_READ_MAX:
        return text
    return re.split("[:：]", _NOISE.sub("", text))[0].lower()


def _is_pay(label: str) -> bool:
    if len(label) > _LABEL_MAX or _PAY.search(label) is None:
        return False
    return not re.search(r"\d{3}", _LABEL_YEAR.sub("", label))  # `연봉5,200` 은 값


def _is_name(cell: _Cell) -> bool:
    """사람 이름이나 이름 + 직함만 든 칸."""
    if _NAME.fullmatch(cell.label):
        name = cell.label
    elif len(cell.text) <= _CELL_READ_MAX and (m := _NAME_TITLE.fullmatch(cell.text.strip(" *"))):
        name = m[1] or m[2]
    else:
        return False
    return name not in NOT_NAMES and not any(word.search(name) for word in (_NOT_A_NAME, _PAY))


def _names_people(rows: Sequence[Sequence[_Cell]]) -> bool:
    last_name: dict[int, int] = {}  # 열 → 사람 이름 모양의 칸이 있는 마지막 줄
    for r, row in enumerate(rows):
        last_name.update((c, r) for c, cell in enumerate(row) if _is_name(cell))
    return any(_labels_a_person(row, {c for c, last in last_name.items() if last > r}) for r, row in enumerate(rows))


def _labels_a_person(row: Sequence[_Cell], named_below: set[int]) -> bool:
    """`named_below` 는 아래에 사람 이름이 있는 열."""
    if any(_PERSON.fullmatch(cell.label) for cell in row) or _heads_are_people(row):
        return True
    maybe = [c for c, cell in enumerate(row) if cell.label in _MAYBE_PERSON]
    return any(c in named_below or any(map(_is_name, row[c + 1:c + 2])) for c in maybe)


def _heads_are_people(row: Sequence[_Cell]) -> bool:
    """`구분 | 홍길동 | 김철수`."""
    if not row or row[0].label != _MAIN_HEAD:
        return False
    heads = [cell for cell in row[1:] if cell.label]
    names = [head for head in heads if len(head.label) >= 3 and _is_name(head)]
    return bool(names) and len(names) == len(heads)


def _block_spans(rows: Sequence[Sequence[_Cell]]) -> Iterable[tuple[int, int]]:
    if not any(_is_pay(cell.label) for row in rows for cell in row) or not _names_people(rows):
        return
    under: set[int] = set()  # 위에 급여 이름표가 있는 열
    for row in rows:
        beside = _beside_pay(row)
        for c, cell in enumerate(row):
            yield from _figures(cell, only_won=c not in under and c not in beside)
        under |= _pay_heads(row)


def _pay_heads(row: Sequence[_Cell]) -> set[int]:
    """급여 이름표가 덮는 열: 그 칸과, 가로로 합쳐 비어 있는 오른쪽 칸."""
    heads: set[int] = set()
    for c, cell in enumerate(row):
        is_merged = c - 1 in heads and not cell.text.strip()
        if is_merged or _is_pay(cell.label):
            heads.add(c)
    return heads


def _beside_pay(row: Sequence[_Cell]) -> set[int]:
    """왼쪽의 급여 이름표에 이어진 값의 칸. `연봉: 5,200` 처럼 한 칸에 든 것도."""
    beside: set[int] = set()
    follows = False
    for c, cell in enumerate(row):
        if _is_pay(cell.label):
            follows = True
            has_value = ":" in cell.text
        else:
            follows = has_value = follows and _continues(cell)
        if has_value:
            beside.add(c)
    return beside


def _continues(cell: _Cell) -> bool:
    """값이거나 값이 없다는 칸. 다른 글이 나오면 급여가 끝난 것."""
    if cell.label in _NONE:
        return True
    if len(cell.text) > _CELL_READ_MAX:
        return False
    rest = _FIGURE.sub("", cell.text)
    return rest != cell.text and _VALUE.fullmatch(_NOISE.sub("", rest)) is not None


def _figures(cell: _Cell, only_won: bool) -> Iterable[tuple[int, int]]:
    """금액으로 읽히는 숫자. `only_won` 이면 `원` 이 붙은 것만."""
    for m in _FIGURE.finditer(cell.text):
        if m["won"] or not (only_won or m["other"]):
            yield cell.start + m.start(), cell.start + m.end()
