"""표가 누구의 급여를 적은 것인지. 급여를 찾는 `salary` 가 금액마다 물음.

사람마다 급여를 적은 표(급여 대장 · 근로계약서)와 직급별 기준표를 가름. 이름표는 표 안 어느 줄에서든 찾음: 제목 줄이 표를 덮거나 머리가 두 줄인 대장, 이름표와 값이 옆으로 놓인 계약서가 있음.
"""
import re
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from functools import cached_property, lru_cache
from typing import NamedTuple

from rag_shared.person_names import PERSON_LABEL, People
from rag_shared.salary_words import LABEL_PAY

_NAME_LABELS = frozenset(("이름", "name"))  # 값이 사람 이름 모양이면 사람
# 사람이 아닌 말(`배우자` · `연구팀`)도 값으로 오는 이름표. 값이 틀림없는 이름일 때만 사람
_MAYBE_PERSON = frozenset("담당자 직원 사원 임직원 근로자 종업원 대상자 수령인 수급자 강사 부서장 팀장 실장 본부장 대표이사 대표자".split())
_LATIN_NAME = re.compile(r"[A-Z][a-z]+(?: [A-Z][a-z]+){1,3}")  # `이름` 아래의 `Maria Santos`
_MAIN_HEADS = frozenset(("", "구분", "항목", "내역", "지급항목"))  # 옆 칸이 모두 사람 이름이면 사람마다 한 열인 표
_KIND = re.compile(r"직종|직군|직무|직급|직급명|직위|직책|지역|도시|근무지|출장지|부서|등급")  # 머리가 이것인 열은 사람이 아님
_TOTAL = re.compile(r"(?:합|총|소|총합|지급)?계|총액|평균|비고")
_NOT_PAY_COLUMN = re.compile(r"번호|사번|코드|일자|날짜|연도|년도|입사|퇴사|생년|연락처|전화|시간|일수|근속|나이|no")
_IN_UNIT = re.compile(r"\S+(?:팀|부|실|본부|센터|과|파트)\s+(\S+)")  # `인사팀 홍길동`
_LABEL_MAX = 12  # 때를 뗀 글이 이보다 길면 이름표가 아니라 문장
_PERIOD = re.compile(r"(?:19|20)\d\d(?:년도?)?|[상하]반기|\d{1,2}(?:월|분기)")
_CELL_READ_MAX = 80  # 이보다 긴 칸은 이름표로 읽지 않음
_NOISE = re.compile(r"\[[^\]]*\]|\([^)]*\)|<[^>]*>|[\s*_`~\\]")  # 가린 자리 · 괄호 · 꾸밈
_SPLIT = re.compile(r"(?<!\\)\|")


class _Cell(NamedTuple):
    start: int
    text: str
    label: str  # 꾸밈을 뗀 글. `이름표: 값` 이면 앞의 것


type _Rows = list[list[_Cell]]


class _Block(NamedTuple):
    rows: _Rows
    widths: list[int]
    end: int


class Tables:
    """글 하나의 표들. 자리를 물으면 그 자리가 든 표의 성격을 답함."""

    def __init__(self, text: str, who: People) -> None:
        self._tables = [_Table(block, who) for block in _blocks(text)]
        self._starts = [table.rows[0][0].start for table in self._tables]

    def _at(self, place: int) -> "list[_Table]":
        """그 자리가 든 표. 표 밖이면 빔."""
        i = bisect_right(self._starts, place) - 1
        return self._tables[i:i + 1] if i >= 0 and place <= self._tables[i].end else []

    def is_about_people(self, place: int) -> bool:
        """줄이나 열마다 한 사람인 표의 값. 번호 · 날짜의 칸은 아님."""
        return any(table.is_about_people(place) for table in self._at(place))

    def is_ledger(self, place: int) -> bool:
        """사람마다 급여를 적은 표의 값. 급여 이름표가 없는 칸(합계 · 식대)도."""
        return any(table.has_pay and table.is_about_people(place) for table in self._at(place))

    def is_of_pay(self, place: int) -> bool:
        """급여 이름표가 있는 표. 직급별 기준표는 아님."""
        return any(table.has_pay and not table.has_kinds for table in self._at(place))

    def is_a_number(self, place: int) -> bool:
        return any(table.is_a_number(place) for table in self._at(place))

    def is_scale(self, place: int) -> bool:
        """직급 · 직종 · 지역마다 정한 표."""
        return any(table.has_kinds and not table.names_people for table in self._at(place))

    @cached_property
    def has_people(self) -> bool:
        """사람을 적은 표가 하나라도 있는지."""
        return any(table.names_people for table in self._tables)


class _Table:
    def __init__(self, block: _Block, who: People) -> None:
        self.rows, self._widths, self.end, self._who = block.rows, block.widths, block.end, who

    @cached_property
    def has_pay(self) -> bool:
        return any(_is_pay(cell.label) for row in self.rows for cell in row)

    @cached_property
    def has_kinds(self) -> bool:
        """첫 칸이 `직급` 이거나, 한 줄 · 첫 열에 직함이 둘 넘게 있음."""
        first = [row[0] for row in self.rows]
        has_titles = any(len(self._who.titles.intersection(cell.label for cell in line)) > 1 for line in (first, *self.rows))
        return has_titles or any(map(_KIND.fullmatch, re.split("[/·,]", first[0].label)))

    @cached_property
    def names_people(self) -> bool:
        labels = {cell.label for row in self.rows for cell in row}
        clear_seen: dict[tuple[str, str], bool] = {}
        if any(PERSON_LABEL.fullmatch(label) for label in labels) or any(_heads_are_people(row, self._who, clear_seen) for row in self.rows):
            return True
        return len(self.rows) > 1 and any(_holds_people(column, self._who, clear_seen) for column in _columns(self.rows, self._widths))

    def is_about_people(self, place: int) -> bool:
        return self.names_people and not self.is_a_number(place)

    @cached_property
    def _numbers(self) -> tuple[list[int], list[bool]]:
        """칸마다 (시작 자리, 번호 · 날짜의 칸인지): 그 이름표의 아래와 바로 오른쪽."""
        starts, flags = [], []
        under: set[int] = set()
        paid: set[int] = set()  # 급여 이름표의 아래: 왼쪽 칸이 `2019년 입사` 여도 번호가 아님
        for row in self.rows:
            heads = {c for c, cell in enumerate(row) if _is_pay(cell.label)}
            named = {c for c, cell in enumerate(row) if _NOT_PAY_COLUMN.search(cell.label)} - heads
            under, paid = (under | named) - heads, (paid - named) | heads
            starts += [cell.start for cell in row]
            beside = {c + 1 for c in named} - paid
            flags += [c in under | beside for c in range(len(row))]
        return starts, flags

    def is_a_number(self, place: int) -> bool:
        starts, flags = self._numbers
        return flags[bisect_right(starts, place) - 1]


def _blocks(text: str) -> Iterator[_Block]:
    """`|` 가 든 줄이 이어진 묶음을 표 하나로 봄."""
    rows: _Rows = []
    widths: list[int] = []
    labels: dict[str, str] = {}
    parsed: dict[str, tuple[list[tuple[int, str, str]], int]] = {}
    offset, end = 0, 0
    for line in (*text.split("\n"), ""):
        if "|" in line:
            cells, width = _row_cells(line, offset, parsed, labels)
            rows.append(cells)
            widths.append(width)
            end = offset + len(line)
        elif rows:
            yield _Block(rows, widths, end)
            rows, widths = [], []
        offset += len(line) + 1


def _row_cells(
    line: str,
    offset: int,
    parsed: dict[str, tuple[list[tuple[int, str, str]], int]],
    labels: dict[str, str],
) -> tuple[list[_Cell], int]:
    if line not in parsed:
        parsed[line] = _parse_cells(line, labels)
    cells, width = parsed[line]
    return [_Cell(offset + start, cell_text, label) for start, cell_text, label in cells], width


def _split_cells(line: str) -> tuple[list[str], int]:
    if "\\|" not in line:
        trimmed = line.rstrip(" \t\r|")
        width = line.count("|") + 1 - int(not line[:line.find("|")].strip())
        return (trimmed.split("|") if trimmed else [""]), width
    parts = _SPLIT.split(line)
    width = len(parts) - int(len(parts) > 1 and not parts[0].strip())
    while len(parts) > 1 and not parts[-1].strip():
        parts.pop()
    return parts, width


def _parse_cells(line: str, labels: dict[str, str]) -> tuple[list[tuple[int, str, str]], int]:
    parts, width = _split_cells(line)
    cells, start = [], 0
    for text in parts:
        if text not in labels:
            labels[text] = _label(text)
        cells.append((start, text, labels[text]))
        start += len(text) + 1
    return (cells[1:] if len(cells) > 1 and not cells[0][1].strip() else cells), width


def _label(text: str) -> str:
    if len(text) > _CELL_READ_MAX:
        return text
    return re.split("[:：]", _NOISE.sub("", text))[0].lower()


def _is_pay_uncached(label: str) -> bool:
    label = _PERIOD.sub("", label)
    if len(label) > _LABEL_MAX or LABEL_PAY.search(label) is None:
        return False
    return not re.search(r"\d{3}", label)  # `연봉5,200` 은 값


@lru_cache(maxsize=1024)
def _is_pay_cached(label: str) -> bool:
    return _is_pay_uncached(label)


def _is_pay(label: str) -> bool:
    return _is_pay_cached(label) if len(label) <= _CELL_READ_MAX else _is_pay_uncached(label)


def _is_name(cell: _Cell, who: People) -> bool:
    return len(cell.text) <= _CELL_READ_MAX and who.is_name(cell.label, cell.text.strip(" *"))


def _cached_is_name(cell: _Cell, who: People, seen: dict[tuple[str, str], bool]) -> bool:
    key = (cell.label, cell.text)
    if key not in seen:
        seen[key] = _is_name(cell, who)
    return seen[key]


def _is_clear_name(cell: _Cell, who: People) -> bool:
    if len(cell.text) > _CELL_READ_MAX:
        return False
    text = cell.text.strip(" *")
    if in_unit := _IN_UNIT.fullmatch(text):
        return who.is_clear_name(in_unit[1], in_unit[1])
    return who.is_clear_name(cell.label, text)


def _cached_is_clear_name(cell: _Cell, who: People, seen: dict[tuple[str, str], bool]) -> bool:
    key = (cell.label, cell.text)
    if key not in seen:
        seen[key] = _is_clear_name(cell, who)
    return seen[key]


def _columns(rows: _Rows, widths: Sequence[int]) -> Iterator[list[_Cell]]:
    """열마다 이름표와 그 아래의 칸. 이름표는 `이름` · `대상자` 이거나, 급여 이름표가 처음 나온 줄(없으면 첫 줄)의 칸."""
    head = next((r for r, row in enumerate(rows) if any(_is_pay(cell.label) for cell in row)), 0)
    totals = [_is_total(row) for row in rows]
    for c in range(max(map(len, rows))):
        top = next((r for r, row in enumerate(rows) if c < len(row) and _is_label(row[c], _NAME_LABELS | _MAYBE_PERSON)), head)
        if c < widths[top]:
            top_cell = rows[top][c] if c < len(rows[top]) else _Cell(0, "", "")
            yield [top_cell, *(row[c] for r, row in enumerate(rows[top + 1:], top + 1) if c < len(row) and not totals[r])]


def _holds_people(column: Sequence[_Cell], who: People, clear_seen: dict[tuple[str, str], bool]) -> bool:
    """`이름` 아래는 하나라도, 그 밖의 열은 모두 이름 모양이고 절반 넘게 틀림없는 이름일 때. `대상자` 는 절반 넘게만."""
    head, *below = column
    below = [cell for cell in below if cell.label.strip("-")]
    name_seen: dict[tuple[str, str], bool] = {}
    if _is_label(head, _NAME_LABELS):
        return any(_cached_is_name(cell, who, name_seen) or _LATIN_NAME.fullmatch(cell.text.strip(" *")) for cell in below)
    if _KIND.fullmatch(head.label) or sum(_cached_is_clear_name(cell, who, clear_seen) for cell in below) * 2 <= len(below):
        return False
    return _is_label(head, _MAYBE_PERSON) or all(_cached_is_name(cell, who, name_seen) or _cached_is_clear_name(cell, who, clear_seen) for cell in below)


def _is_total(row: Sequence[_Cell]) -> bool:
    return any(_TOTAL.fullmatch(cell.label) for cell in row)


@lru_cache(maxsize=1024)
def _is_label_text_cached(label: str, labels: frozenset[str]) -> bool:
    return not labels.isdisjoint(re.split("[/·,]", label))


def _is_label(cell: _Cell, labels: frozenset[str]) -> bool:
    """`이름/직급` 처럼 함께 적은 것도."""
    if len(cell.label) <= _CELL_READ_MAX:
        return _is_label_text_cached(cell.label, labels)
    return not labels.isdisjoint(re.split("[/·,]", cell.label))


def _heads_are_people(row: Sequence[_Cell], who: People, clear_seen: dict[tuple[str, str], bool]) -> bool:
    """`구분 | 홍길동 | 김철수 | 합계`."""
    heads = [cell for cell in row[1:] if cell.label and not _TOTAL.fullmatch(cell.label)]
    if not heads or row[0].label not in _MAIN_HEADS:
        return False
    return all(_cached_is_clear_name(cell, who, clear_seen) for cell in heads)
