"""표에서 특정 사람의 급여 금액을 찾음(15차 회신 1절 1번의 `성명` · `사원명` 표, 2026-12-27 사용자: 특정 사람의 연봉은 어느 문서에도 남으면 안 됨).

사람과 급여 이름표가 **한 표에 함께** 있을 때만 가림. 직급별 기준표(`직급 | 연봉`)에는 사람이 없어 그대로 남음.
이름표는 표 안 어느 줄에서든 찾음: 제목 줄이 표를 덮거나 머리가 두 줄인 급여 대장, 이름표와 값이 옆으로 놓인 계약서가 있음.
"""
# shortcut: `|` 로 그린 표만 봄(탭 · 쉼표 · HTML 표 · 목록, 순번으로만 이어진 두 표, 한글로 적은 금액은 남음), 급여를 찾는 모델을 넣을 때 함께 풂
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import NamedTuple

from rag_shared.person_names import TITLES, is_clear_name, is_labelled_with_a_name, is_name

PAY_WORDS = "급여|연봉|월급|기본급|상여|임금|성과급|인센티브|퇴직금|봉급"  # 글과 표에서 모두 급여인 말(`salary.py`)
_PAY = re.compile(PAY_WORDS + "|수당|(?:수령|지급)(?:금?액|총액)|총지급|시급(?!성)|일급|주급|(?<!유지)(?<!하자)(?<!개)보수(?!교육|공사)|salary")
_PERSON = re.compile(r".*성명|성명(?:[/·,]|및).*|사원명(?:(?:[/·,]|및).*)?|성함|(?:임?직원|근로자|종업원|대상자|수급자|수령인|담당자|강사)명"
                     r"|(?:임?직원|사원|근로자|종업원|대상자|수급자|수령인|담당자|강사)이름|사번|사원번호|직원번호")
_NAME_LABELS = frozenset(("이름", "name"))  # 값이 사람 이름 모양이면 사람
# 사람이 아닌 말(`배우자` · `연구팀`)도 값으로 오는 이름표. 값이 틀림없는 이름일 때만 사람
_MAYBE_PERSON = frozenset("담당자 직원 사원 임직원 근로자 종업원 대상자 수령인 수급자 강사 부서장 팀장 실장 본부장 대표이사 대표자".split())
_MAIN_HEADS = frozenset(("", "구분", "항목", "내역", "지급항목"))  # 옆 칸이 모두 사람 이름이면 사람마다 한 열인 표
_TITLES = frozenset(TITLES.split("|"))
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
    above: str  # 표 바로 앞의 글 한 줄
    gap: int  # 앞 표와의 사이에 있는 글의 줄 수


def salary_table_spans(text: str) -> Iterable[tuple[int, int]]:
    for table in _tables(text):
        if _has_pay(table.rows) and _names_people(table):
            yield from _amounts(table.rows)


def pay_tables_left(text: str) -> int:
    """급여 이름표에 이어진 금액이 있는데 사람이 보이지 않아 가리지 않은 표의 수(기준표로 본 것)."""
    return sum(_has_pay_money(table.rows) and not _names_people(table) for table in _tables(text))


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
            yield _Table(rows, between[-1] if between else "", len(between))
            rows, between = [], []
        if line.strip() and "|" not in line:
            between.append(line)
        offset += len(line) + 1


def _goes_on(last: _Table, table: _Table) -> bool:
    """이름표가 하나도 없이 값부터 시작하고 칸 수가 같은 표. 사이에는 쪽의 머리글 한 줄까지."""
    is_apart = table.gap > 1 or table.above.startswith("#")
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


def _has_pay(rows: _Rows) -> bool:
    return any(_is_pay(cell.label) for row in rows for cell in row)


def _is_name(cell: _Cell) -> bool:
    return len(cell.text) <= _CELL_READ_MAX and is_name(cell.label, cell.text.strip(" *"))


def _is_clear_name(cell: _Cell) -> bool:
    return len(cell.text) <= _CELL_READ_MAX and is_clear_name(cell.label, cell.text.strip(" *"))


def _names_people(table: _Table) -> bool:
    return any((_has_person_label(table.rows), _has_name_column(table.rows), _is_one_persons(table)))


def _has_person_label(rows: _Rows) -> bool:
    if any(_PERSON.fullmatch(cell.label) for row in rows for cell in row) or any(map(_heads_are_people, rows)):
        return True
    return _names_under(rows, _NAME_LABELS, _is_name) or _names_under(rows, _MAYBE_PERSON, _is_clear_name)


def _names_under(rows: _Rows, labels: frozenset[str], is_person: Callable[[_Cell], bool]) -> bool:
    """이름표의 바로 오른쪽이나 아래에 사람 이름이 있는지."""
    labelled: set[int] = set()  # 위에 이름표가 있는 열
    for row in rows:
        marks = {c for c, cell in enumerate(row) if _is_label(cell, labels)}
        beside = {c + 1 for c in marks}
        if any(is_person(cell) for c, cell in enumerate(row) if c in labelled or c in beside):
            return True
        labelled |= marks
    return False


def _is_label(cell: _Cell, labels: frozenset[str]) -> bool:
    """`이름/직급` 처럼 함께 적은 것도."""
    return not labels.isdisjoint(re.split("[/·,]", cell.label))


def _heads_are_people(row: Sequence[_Cell]) -> bool:
    """`구분 | 홍길동 | 김철수`."""
    heads = [cell for cell in row[1:] if cell.label]
    if not heads or row[0].label not in _MAIN_HEADS:
        return False
    return all(map(_is_clear_name, heads))


def _has_name_column(rows: _Rows) -> bool:
    """이름표 없이 급여 이름표의 아래 줄이 모두 사람 이름인 열: `구분 | 연봉` 아래의 `홍길동`."""
    head = next(r for r, row in enumerate(rows) if any(_is_pay(cell.label) for cell in row))
    filled = [(c, cell) for row in rows[head + 1:] for c, cell in enumerate(row) if cell.label.strip("-")]
    not_names = {c for c, cell in filled if not _is_clear_name(cell)}
    return any(c not in not_names for c, _ in filled)


def _is_one_persons(table: _Table) -> bool:
    """사람마다 한 표: 바로 앞줄이 `성명: 홍길동` 이거나 `홍길동 과장` 뿐. 직급이 둘 넘게 나오면 기준표."""
    if len(table.above) > _CELL_READ_MAX or len({cell.label for row in table.rows for cell in row} & _TITLES) > 1:
        return False
    line = _LINE_MARKS.sub("", table.above)
    return is_labelled_with_a_name(line) or is_clear_name(_NOISE.sub("", line), line)


# --- 금액의 자리 --------------------------------------------------------------------------------------------------
def _amounts(rows: _Rows) -> Iterable[tuple[int, int]]:
    """급여 이름표에 이어진 수, 그리고 어느 열이든 `원` 이나 천 단위 쉼표가 든 수(합계 · 식대 · 실수령)."""
    for cell, is_pay in _with_pay(rows):
        found = _FIGURE.finditer(cell.text) if is_pay else filter(_is_money, _FIGURE.finditer(cell.text))
        yield from ((cell.start + m.start(), cell.start + m.end()) for m in found if _is_money(m) or not m["other"])


def _has_pay_money(rows: _Rows) -> bool:
    """급여 이름표에 이어져 금액만 든 칸이 있는지. `최초 60일은 유급, 축하금 100만 원` 처럼 풀어 쓴 기준은 아님."""
    values = (cell for cell, is_pay in _with_pay(rows) if is_pay and _continues(cell))
    return any(_is_money(m) for cell in values for m in _FIGURE.finditer(cell.text))


def _is_money(figure: re.Match) -> bool:
    """이름표가 없어도 금액이 분명한 수."""
    return bool(figure["won"] or _THOUSANDS.search(figure[0]))


def _with_pay(rows: _Rows) -> Iterator[tuple[_Cell, bool]]:
    """(칸, 급여 이름표에 이어진 칸인지)."""
    under: set[int] = set()  # 위에 급여 이름표가 있는 열
    for row in rows:
        beside = _beside_pay(row)
        yield from ((cell, c in under or c in beside) for c, cell in enumerate(row))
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
