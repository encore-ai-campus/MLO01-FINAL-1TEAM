"""읽은 답 → 글과 표. `fixtures/text_reading` 은 두 모델이 지어낸 그림에 실제로 돌려준 답에서 쓰는 칸만 남긴 것.
`layout_*` 은 도장 · 그래프 인식을 끄고 받은 답이라, 그래프의 시험은 서버 프로그램의 소스에서 본 모양으로 지어냄."""
import json
import math
from pathlib import Path

import pytest

from rag_api.capture.words import as_lines
from rag_shared.text_reading import Cell, Table, Text, wire

FIXTURES = Path(__file__).parents[1] / "fixtures/text_reading"
FORM = [("신청부서", "품질관리팀"), ("문서번호", "GA-2025-5108"), ("신청금액", "1,521,000원"), ("사용예정일", "2025-08-17"), ("사유", "직무교육이수")]
APPROVALS = [("구분", "업무내용", "팀장", "본부장", "대표이사"), ("계약", "용역계약체결", "600만원이하", "1,800만원이하", "1,800만원초과"), ("", "공사도급계약", "800만원이하", "5,600만원이하", "5,600만원초과"),
             ("구매", "소모품구매", "100만원이하", "900만원이하", "900만원초과"), ("", "비품구매", "200만원이하", "800만원이하", "800만원초과"),
             ("경비", "광고비집행", "500만원이하", "4,000만원이하", "4,000만원초과"), ("", "회의비집행", "600만원이하", "4,200만원이하", "4,200만원초과")]


def saved(name: str) -> list:
    return wire.blocks(wire.APIS[name.split("_")[0]], (FIXTURES / f"{name}.json").read_bytes())


def grid(table: Table) -> list[tuple[str, ...]]:
    """띄어쓰기는 모델마다 달라 빼고 봄."""
    texts = {(cell.row, cell.column): "".join(cell.text.split()) for cell in table.cells}
    rows, columns = (max(place[i] for place in texts) + 1 for i in (0, 1))
    return [tuple(texts.get((row, column), "") for column in range(columns)) for row in range(rows)]


@pytest.mark.parametrize("name", ["ocr_form", "layout_form"])
def test_a_form_in_a_capture(name):
    blocks = saved(name)
    [form] = [block for block in blocks if isinstance(block, Table)]
    assert grid(form) == FORM
    lines = ["".join(line.split()) for line in as_lines(blocks)]
    assert lines[:4] == ["문서관리시스템", "홈>결재>결재요청", "비품구매신청서", "신청부서|품질관리팀"]
    assert lines[8] == "신청금액이한도를넘었습니다." and lines[9].startswith("오류코드:ERR-APRV-41")


@pytest.mark.parametrize("name", ["ocr_table", "layout_table"])
def test_an_approval_table_in_a_scan(name):
    """이름표가 두 줄에 걸친 전결표."""
    blocks = saved(name)
    [table] = [block for block in blocks if isinstance(block, Table)]
    assert grid(table) == APPROVALS
    assert [(cell.row, cell.column, cell.rows) for cell in table.cells if cell.rows > 1] == [(1, 0, 2), (3, 0, 2), (5, 0, 2)]
    before = ["".join(line.split()) for line in as_lines(blocks[:blocks.index(table)])]
    assert before[-1].startswith("[별표1]") and "제34조(목적)" in before


def found(*pieces, turn: float = 0.0) -> list:
    """(글, 왼쪽, 위, 오른쪽[, 높이]) → 블록. `turn` 만큼 기울여 보냄."""
    def corners(left, top, right, height=20):
        return [[x * math.cos(turn) - y * math.sin(turn), x * math.sin(turn) + y * math.cos(turn)]
                for x, y in ((left, top), (right, top), (right, top + height), (left, top + height))]
    page = {"rec_texts": [text for text, *_ in pieces], "rec_polys": [corners(*place) for _, *place in pieces]}
    return wire.blocks(wire.APIS["ocr"], json.dumps({"result": {"ocrResults": [{"prunedResult": page}]}}).encode())


ROWS = (("신청금액", 10, 100, 90), ("1,141,000원", 300, 104, 420), ("사유", 10, 140, 50), ("출장", 300, 138, 340))
SIDE_BY_SIDE = Table((Cell(0, 0, 1, 1, "신청금액"), Cell(0, 1, 1, 1, "1,141,000원"), Cell(1, 0, 1, 1, "사유"), Cell(1, 1, 1, 1, "출장")), guessed=True)


@pytest.mark.parametrize("turn", [0, 0.03, -0.03])
def test_pieces_at_one_height_are_one_row_even_when_tilted(turn):
    title = ("출장비 신청서", 10, 40, 400)
    assert found(*reversed(ROWS), title, turn=turn) == [Text("출장비 신청서"), SIDE_BY_SIDE]


def test_one_row_alone_is_not_a_table():
    assert found(("여비 규정", 10, 2, 90), ("GA-1", 300, 0, 340), ("제1조", 10, 40, 60)) == [Text("여비 규정 | GA-1", "row"), Text("제1조")]
    assert [block.box for block in found(("나", 300, 0, 340), ("가", 10, 2, 90))] == [(10, 0, 340, 22)]


def test_a_line_between_two_tables_stays_a_line():
    below = [(text, left, top + 100, right) for text, left, top, right in ROWS]
    assert found(*ROWS, ("제3조(기준)은 다음과 같다", 10, 180, 310), *below) == [SIDE_BY_SIDE, Text("제3조(기준)은 다음과 같다"), SIDE_BY_SIDE]


def test_a_short_line_after_a_table_stays_a_line():
    assert found(*ROWS, ("끝.", 10, 180, 30)) == [SIDE_BY_SIDE, Text("끝.")]
    indented = [(text, left + 90, top, right + 90) for text, left, top, right in ROWS]
    assert found(*indented, ("끝.", 10, 180, 30), ("1. 여비", 50, 220, 300))[1:] == [Text("끝."), Text("1. 여비")]


def test_a_label_over_two_rows_with_no_head_above_it():
    [table] = found(("팀장", 200, 0, 240), ("본부장", 300, 0, 360), ("계약", 10, 20, 50), ("이하", 200, 40, 240), ("초과", 300, 40, 340))
    assert table.cells == (Cell(0, 0, 2, 1, "계약"), Cell(0, 1, 1, 1, "팀장"), Cell(0, 2, 1, 1, "본부장"), Cell(1, 1, 1, 1, "이하"), Cell(1, 2, 1, 1, "초과"))


def test_pieces_that_share_a_column_are_not_lost():
    [table] = found(("합계", 10, 0, 300), ("비고", 400, 0, 440), ("1", 10, 40, 20), ("2", 200, 40, 210), ("3", 400, 40, 410))
    assert [cell.text for cell in table.cells] == ["합계", "비고", "1 2", "3"]


def test_blank_pieces_and_an_empty_picture():
    assert found(("", 0, 0, 10), (" ", 50, 0, 60), ("줄", 10, 0, 30)) == [Text("줄")]
    assert found() == []


def laid(label: str, content: str) -> list:
    blocks = [{"block_label": label, "block_content": content, "block_bbox": [1, 2, 30, 40]}]
    return wire.blocks(wire.APIS["layout"], json.dumps({"result": {"layoutParsingResults": [{"prunedResult": {"parsing_res_list": blocks}}]}}).encode())


def test_joined_cells_push_the_next_ones_aside():
    [table] = laid("table", '<table><tr><th rowspan="2">직급</th><th colspan="2">여비 &amp; 일비</th></tr><tr><td>국내<br>출장</td><td>해외</td></tr>'
                            '<tr><td>부장</td><td>1</td><td></td></tr></table>')
    assert table.cells == (Cell(0, 0, 2, 1, "직급"), Cell(0, 1, 1, 2, "여비 & 일비"), Cell(1, 1, 1, 1, "국내 출장"), Cell(1, 2, 1, 1, "해외"),
                           Cell(2, 0, 1, 1, "부장"), Cell(2, 1, 1, 1, "1"), Cell(2, 2, 1, 1, ""))


def test_a_wrong_number_of_joined_cells_is_cut():
    [table] = laid("table", '<table><tr><td rowspan="999999999" colspan="999999999">가</td></tr><tr><td>나</td></tr></table>')
    assert table.cells == (Cell(0, 0, 2, 1000, "가"), Cell(1, 1000, 1, 1, "나"))


def test_a_chart_is_a_table_and_pictures_say_nothing():
    assert laid("chart", "분기 | 매출\n1분기 | 12\n") == [Table((Cell(0, 0, 1, 1, "분기"), Cell(0, 1, 1, 1, "매출"), Cell(1, 0, 1, 1, "1분기"), Cell(1, 1, 1, 1, "12")), chart=True)]
    assert laid("image", "") == laid("table", "") == laid("chart", " \n") == []
    assert laid("text", "오류 코드: ERR-1\n\n발생 시각") == [Text("오류 코드: ERR-1", "paragraph"), Text("발생 시각", "paragraph")]
    assert laid("text", "글")[0].box == (1, 2, 30, 40)


@pytest.mark.parametrize("html", ["<table><td>줄 밖</td></table>", '<table><tr><td rowspan="둘">가</td></tr></table>'])
def test_a_table_of_another_shape_is_refused(html):
    with pytest.raises((IndexError, ValueError)):
        laid("table", html)


def test_a_table_without_cells_comes_as_lines():
    """PaddleX 는 표의 모양을 찾지 못하면 HTML 이 아니라 읽은 글을 그대로 보냄."""
    def of(content):
        return laid("table", content)
    assert of("팀장 300만원 이하\n\n본부장 3,000만원 < 이하") == [Text("팀장 300만원 이하", "paragraph"), Text("본부장 3,000만원 < 이하", "paragraph")]
    assert of("<table><caption>전결</caption></table>") == [Text("전결", "paragraph")]
    assert of("<table></table>") == of("") == []
