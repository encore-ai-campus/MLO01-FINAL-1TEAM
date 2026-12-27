"""표에서 특정 사람의 급여 금액을 찾음(15차 회신 1절 1번의 `성명` · `사원명` 표, 2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨).

사람과 급여가 **한 표나 같은 절의 앞 글 · 앞 표에 함께** 있을 때만 가림. 직급별 기준표(`직급 | 연봉`)에는 사람이 없어 그대로 남음.
이름표는 표 안 어느 줄에서든 찾음: 제목 줄이 표를 덮거나 머리가 두 줄인 급여 대장, 이름표와 값이 옆으로 놓인 계약서가 있음.
확실한 것만 가림. 놓친 것은 `salary_left.py` 가 넓게 보아 사람에게 보냄: 모양이 새로 나올 때마다 여기에 낱말을 더하지 않음.
"""
import re
from collections.abc import Iterable, Iterator, Sequence
from itertools import pairwise
from typing import NamedTuple

from rag_shared.person_names import TITLES, introduces_a_person, is_clear_name, is_name

PAY_WORDS = "급여|연봉|월급|기본급|상여|임금|성과급|인센티브|퇴직금|봉급"  # 글과 표에서 모두 급여인 말(`salary.py`)
_PAY = re.compile(PAY_WORDS + "|수당|(?:수령|지급)(?:금?액|총액)|총지급|시급(?!성)|일급|주급|(?<!유지)(?<!하자)(?<!개)보수(?!교육|공사)|salary")
_PERSON = re.compile(r".*성명|성명(?:[/·,]|및).*|사원명(?:(?:[/·,]|및).*)?|성함|(?:임?직원|근로자|종업원|대상자|수급자|수령인|담당자|강사)명"
                     r"|(?:임?직원|사원|근로자|종업원|대상자|수급자|수령인|담당자|강사)이름|사번|사원번호|직원번호")
_NAME_LABELS = frozenset(("이름", "name"))  # 값이 사람 이름 모양이면 사람
# 사람이 아닌 말(`배우자` · `연구팀`)도 값으로 오는 이름표. 값이 틀림없는 이름일 때만 사람
_MAYBE_PERSON = frozenset("담당자 직원 사원 임직원 근로자 종업원 대상자 수령인 수급자 강사 부서장 팀장 실장 본부장 대표이사 대표자".split())
_MAIN_HEADS = frozenset(("", "구분", "항목", "내역", "지급항목"))  # 옆 칸이 모두 사람 이름이면 사람마다 한 열인 표
_TITLES = frozenset(TITLES.split("|"))
_KIND = re.compile(r"직종|직군|직무|직급|직급명|직위|직책|지역|도시|근무지|출장지|부서|등급")  # 머리가 이것인 열은 사람이 아님
_TOTAL = re.compile(r"(?:합|총|소|총합|지급)?계|총액|평균|비고")
_NOT_PAY_COLUMN = re.compile(r"번호|사번|코드|일자|날짜|연도|년도|입사|퇴사|생년|연락처|전화|시간|일수|근속|나이|no")
_IN_UNIT = re.compile(r"\S+(?:팀|부|실|본부|센터|과|파트)\s+(\S+)")  # `인사팀 홍길동`
_NEAR = 5  # 표 앞의 글을 이만큼 봄
_LABEL_MAX = 12  # 때를 뗀 글이 이보다 길면 이름표가 아니라 문장
_PERIOD = re.compile(r"(?:19|20)\d\d(?:년도?)?|[상하]반기|\d{1,2}(?:월|분기)")
_CELL_READ_MAX = 80  # 이보다 긴 칸은 이름표로 읽지 않음
_NOISE = re.compile(r"\[[^\]]*\]|\([^)]*\)|<[^>]*>|[\s*_`~\\]")  # 가린 자리 · 괄호 · 꾸밈
_LINE_MARKS = re.compile(r"^[\s#>*-]+|[\s*]+$")
_SPLIT = re.compile(r"(?<!\\)\|")
_NONE = frozenset(("", "-", "없음", "협의", "해당없음", "별도협의"))  # 값이 없다는 칸: 옆의 급여 값이 이어짐
# 앞의 것(날짜 · 등급 · 작은 수 + 단위)은 금액이 아님. 숫자는 한 번에 지나감(되짚지 않음)
_FIGURE = re.compile(
    r"(?P<other>(?:19|20)\d\d(?:\s*년|\s*[-./]\s*\d{1,2}(?:\s*[-./]\s*\d{1,2})?(?![\d,]))|[A-Za-z]-?\d{1,2}(?![\d,.])"
    r"|(?<!\d)\d{1,3}(?:\.\d+)?\s*(?:[일월%년회차]|호봉|명|개월|시간|등급|급(?!여)))"
    r"|\d[\d,]*+(?:\.\d++)?(?:\s*+[십백천만억]++)?(?P<won>\s*+원)?")
_THOUSANDS = re.compile(r"\d,\d{3}(?!\d)")
_VALUE = re.compile(r"(?:[연월약총금\W]|세전|세후|원|[십백천만억])*+")


class _Cell(NamedTuple):
    start: int
    text: str
    label: str  # 꾸밈을 뗀 글. `이름표: 값` 이면 앞의 것


type _Rows = list[list[_Cell]]


class _Table(NamedTuple):
    rows: _Rows
    above: list[str]  # 같은 절에서 표 앞에 나온 글. 앞 표가 있으면 그 뒤의 것만


def salary_table_spans(text: str) -> Iterable[tuple[int, int]]:
    before: _Table | None = None  # 같은 절의 앞 표
    for table in _tables(text):
        is_same_section = not any(line.startswith("#") for line in table.above)
        if _is_persons_pay(table, before if is_same_section else None):
            yield from _amounts(table.rows)
        before = table


def _is_persons_pay(table: _Table, before: _Table | None) -> bool:
    near = [line for line in table.above[-_NEAR:] if len(line) <= 2 * _CELL_READ_MAX]
    if _has_pay(table.rows):
        return _names_people(table.rows) or _is_one_persons(table, near, before)
    return any(_PERSON.fullmatch(cell.label) for row in table.rows for cell in row) and any(re.search(PAY_WORDS, line) for line in near)


# --- 표 나누기 ---------------------------------------------------------------------------------------------------
def _tables(text: str) -> list[_Table]:
    """`|` 가 든 줄이 이어진 묶음을 표 하나로 봄. 쪽을 넘으며 갈라진 표는 앞 표에 이음."""
    tables: list[_Table] = []
    for table in _blocks(text):
        if tables and _goes_on(tables[-1], table):
            tables[-1].rows.extend(table.rows)
        else:
            tables.append(table)
    return tables


def _blocks(text: str) -> Iterator[_Table]:
    rows: _Rows = []
    between: list[str] = []
    offset = 0
    for line in (*text.split("\n"), ""):
        if "|" in line:
            rows.append(_cells(line, offset))
        elif rows:
            yield _Table(rows, between)
            rows, between = [], []
        if line.strip() and "|" not in line:
            between.append(line)
        offset += len(line) + 1


def _goes_on(last: _Table, table: _Table) -> bool:
    """이름표가 하나도 없이 값부터 시작하고 칸 수가 같은 표. 사이에는 쪽의 머리글 한 줄까지."""
    is_apart = len(table.above) > 1 or any(line.startswith("#") for line in table.above)
    if is_apart or len(last.rows[0]) != len(table.rows[0]):
        return False
    starts_with_values = any(not m["other"] for cell in table.rows[0] for m in _FIGURE.finditer(cell.text))
    return starts_with_values and not any(_is_pay(cell.label) or _PERSON.fullmatch(cell.label) for row in table.rows for cell in row)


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


# --- 급여와 사람이 있는지 -------------------------------------------------------------------------------------------
def _is_pay(label: str) -> bool:
    label = _PERIOD.sub("", label)
    if len(label) > _LABEL_MAX or _PAY.search(label) is None:
        return False
    return not re.search(r"\d{3}", label)  # `연봉5,200` 은 값


def is_person_label(text: str) -> bool:
    return _PERSON.fullmatch(_label(text)) is not None


def _has_pay(rows: _Rows) -> bool:
    return any(_is_pay(cell.label) for row in rows for cell in row)


def _is_name(cell: _Cell) -> bool:
    return len(cell.text) <= _CELL_READ_MAX and is_name(cell.label, cell.text.strip(" *"))


def _is_clear_name(cell: _Cell) -> bool:
    if len(cell.text) > _CELL_READ_MAX:
        return False
    text = cell.text.strip(" *")
    if in_unit := _IN_UNIT.fullmatch(text):
        return is_clear_name(in_unit[1], in_unit[1])
    return is_clear_name(cell.label, text)


def _names_people(rows: _Rows) -> bool:
    if any(_PERSON.fullmatch(cell.label) for row in rows for cell in row) or any(map(_heads_are_people, rows)):
        return True
    return any(map(_holds_people, _columns(rows))) or any(_names_beside(row) for row in rows)


def _columns(rows: _Rows) -> Iterator[list[_Cell]]:
    """열마다 이름표와 그 아래의 칸. 이름표는 `이름` · `대상자` 이거나, 급여 이름표가 처음 나온 줄의 칸."""
    head = next(r for r, row in enumerate(rows) if any(_is_pay(cell.label) for cell in row))
    for c in range(max(map(len, rows))):
        top = next((r for r, row in enumerate(rows) if c < len(row) and _is_label(row[c], _NAME_LABELS | _MAYBE_PERSON)), head)
        if c < len(rows[top]):
            yield [rows[top][c], *(row[c] for row in rows[top + 1:] if c < len(row) and not _is_total(row))]


def _holds_people(column: Sequence[_Cell]) -> bool:
    """`이름` 아래는 하나라도, 그 밖의 열은 모두 이름 모양이고 절반 넘게 틀림없는 이름일 때. `대상자` 는 절반 넘게만."""
    head, *below = column
    below = [cell for cell in below if cell.label.strip("-")]
    if _is_label(head, _NAME_LABELS):
        return any(map(_is_name, below))
    if _KIND.fullmatch(head.label) or sum(map(_is_clear_name, below)) * 2 <= len(below):
        return False
    return _is_label(head, _MAYBE_PERSON) or all(_is_name(cell) or _is_clear_name(cell) for cell in below)


def _names_beside(row: Sequence[_Cell]) -> bool:
    """이름표의 바로 오른쪽에 이름: `이름 | 홍길동`."""
    pairs = [*pairwise(row)]
    by_name = any(_is_name(value) for label, value in pairs if _is_label(label, _NAME_LABELS))
    return by_name or any(_is_clear_name(value) for label, value in pairs if _is_label(label, _MAYBE_PERSON))


def _is_total(row: Sequence[_Cell]) -> bool:
    return any(_TOTAL.fullmatch(cell.label) for cell in row)


def _is_label(cell: _Cell, labels: frozenset[str]) -> bool:
    """`이름/직급` 처럼 함께 적은 것도."""
    return not labels.isdisjoint(re.split("[/·,]", cell.label))


def _heads_are_people(row: Sequence[_Cell]) -> bool:
    """`구분 | 홍길동 | 김철수 | 합계`."""
    heads = [cell for cell in row[1:] if cell.label and not _TOTAL.fullmatch(cell.label)]
    if not heads or row[0].label not in _MAIN_HEADS:
        return False
    return all(map(_is_clear_name, heads))


def _is_one_persons(table: _Table, near: Sequence[str], before: _Table | None) -> bool:
    """사람마다 한 표: 앞 글이 `성명: 홍길동` · `홍길동 과장` 이거나 앞 표가 한 사람의 인적사항. 직급별 기준표는 아님."""
    labels = {cell.label for row in table.rows for cell in row}
    if len(labels & _TITLES) > 1 or any(_KIND.fullmatch(cell.label) for cell in table.rows[0][:1]):
        return False
    return _is_about_one(near) or _is_profile(before.rows if before else [])


def _is_about_one(near: Sequence[str]) -> bool:
    last = _LINE_MARKS.sub("", near[-1]) if near else ""
    return is_clear_name(_NOISE.sub("", last), last) or any(map(introduces_a_person, near))


def _is_profile(rows: _Rows) -> bool:
    """`성명 | 홍길동 | 사번 | 10234` 처럼 한 사람만 적은 표."""
    is_labelled = any(_PERSON.fullmatch(cell.label) or _is_label(cell, _NAME_LABELS) for row in rows for cell in row)
    return is_labelled and sum(_is_name(cell) for row in rows for cell in row) == 1


# --- 금액의 자리 --------------------------------------------------------------------------------------------------
def _amounts(rows: _Rows) -> Iterable[tuple[int, int]]:
    """급여 이름표에 이어진 수, 그리고 번호 · 날짜의 열이 아니면 세 자리가 넘는 수(합계 · 식대 · 실수령)."""
    under: set[int] = set()  # 위에 급여 이름표가 있는 열
    skipped: set[int] = set()  # 번호 · 날짜의 열
    for row in rows:
        heads = _pay_heads(row)
        numbers = {c for c, cell in enumerate(row) if _NOT_PAY_COLUMN.search(cell.label)} - heads
        skipped = (skipped | numbers) - heads
        pay = under | _beside_pay(row)
        plain = set(range(len(row))) - skipped - {c + 1 for c in numbers}
        for c, cell in enumerate(row):
            yield from _figures(cell, 1 if c in pay else 3 if c in plain else None)
        under |= heads


def _figures(cell: _Cell, least: int | None) -> Iterable[tuple[int, int]]:
    """금액이 분명한 수와, `least` 자리가 넘는 수."""
    for m in _FIGURE.finditer(cell.text):
        digits = 0 if least is None or m["other"] else sum(map(str.isdigit, m[0]))
        is_money = bool(m["won"] or _THOUSANDS.search(m[0]))
        if is_money or 0 < (least or 0) <= digits:
            yield cell.start + m.start(), cell.start + m.end()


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
