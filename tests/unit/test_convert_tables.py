"""표: 합친 칸, 여러 줄 머리, 첫 줄의 별표 제목. 파일에서 조각의 본문까지."""
import pytest
from convert_files import docx, hp, hrun, htbl, hwpx, tbl, tc

from rag_pipeline.convert.blocks import Block, Cell
from rag_pipeline.convert.errors import Limits
from rag_pipeline.convert.read import run
from rag_pipeline.convert.tables import table
from rag_shared.chunk_split import merge_sections, split_block

LIMITS = Limits(max_pages=300, timeout_seconds=60)


def cell(row, column, text, rows=1, columns=1):
    return Cell(row, column, rows, columns, [Block(text)])


def rows_of(*cells):
    return table(list(cells))[0].rows


def span(text, columns):
    return tc(text, f'<w:gridSpan w:val="{columns}"/>')


def down(text=None):
    return tc("<w:p/>", "<w:vMerge/>") if text is None else tc(text, '<w:vMerge w:val="restart"/>')


def read(*rows):
    done = run(docx("앞 문장이다.", tbl(*rows), "끝 문장이다."), "docx", LIMITS)
    return done.markdown, tuple(code.removeprefix("WARN:CONVERT_") for code in done.warnings)


def test_a_cell_merged_down_repeats_and_one_merged_across_does_not():
    found = rows_of(cell(0, 0, "구분"), cell(0, 1, "한도", columns=3), cell(1, 0, "숙박", rows=2), cell(1, 1, "서울"), cell(1, 2, "12만", columns=2),
                    cell(2, 1, "그 밖"), cell(2, 2, "9만", columns=2))
    assert found == (("구분", "한도", ""), ("숙박", "서울", "12만"), ("숙박", "그 밖", "9만"))


def test_columns_that_only_shape_the_form_are_left_out():
    assert rows_of(cell(0, 0, "신고서", columns=16), cell(1, 0, "성명", columns=5), cell(1, 5, "", columns=3), cell(1, 8, "소속", columns=8)) == (("신고서", ""), ("성명", "소속"))


def test_a_table_of_one_cell_becomes_paragraphs():
    blocks = [Block("제1조(목적) 가"), Block("제2조(정의) 나")]
    assert table([Cell(0, 0, 1, 1, blocks)]) == blocks


HEAD = ((down("단위 업무"), down("세부 사항"), span("전결권자", 3)), (down(), down(), "담당", "팀장", "본부장"))


def test_a_head_of_two_lines_is_folded_into_the_first():
    markdown, _ = read(*HEAD, ("인사", "채용", "", "", "○"), ("인사", "교육", "○", "", ""))
    assert "| 단위 업무 | 세부 사항 | 전결권자 담당 | 팀장 | 본부장 |\n| --- |" in markdown and "| 단위 업무 | 세부 사항 | 담당 | 팀장 | 본부장 |" in markdown


def test_every_chunk_of_a_long_table_knows_whose_column_it_is():
    rows = tuple((f"업무{i}", f"{i}번째 세부 사항을 자세히 적은 글", "", "○", "") for i in range(80))
    chunks = [chunk for _, body in merge_sections(read(*HEAD, *rows)[0]) for chunk in split_block(body) if "○" in chunk]
    assert len(chunks) > 2 and all("전결권자 담당 | 팀장 | 본부장" in chunk for chunk in chunks)


@pytest.mark.parametrize("rows", [
    ((down("신고인"), "성명", span("홍길동", 2)), (down(), "소속", "총무", "대리"), ("끝", "가", "나", "다")),  # 왼쪽 이름만 합친 신청서
    ((down("구분"), span("한도", 2)), (down(), "서울", ""), ("숙박", "12만", "9만")),  # 합친 칸 아래가 빔
    (("구분", span("한도", 2)), ("숙박", "12만", "9만"))])
def test_other_first_lines_are_not_folded(rows):
    first = read(*rows)[0].split("\n\n")[1].splitlines()[0]
    assert first.startswith(("| 신고인 | 성명 | 홍길동 |", "| 구분 | 한도 |"))


def test_the_form_name_in_the_first_line_of_a_table_is_its_title():
    markdown, codes = read((span("[별지 1] 표준근로계약서", 2),), ("성명", "소속"), ("", "직위"))
    assert markdown.split("\n\n")[1:3] == ["## 별지 1 표준근로계약서", "| 성명 | 소속 |\n| --- | --- |\n|  | 직위 |"] and codes == ()
    markdown, _ = read((span("[별표 1]에 따른 금액", 2),), ("서울", "12만"))
    assert "##" not in markdown and "| [별표 1]에 따른 금액 |" in markdown


def test_a_table_inside_a_cell_is_written_once():
    inner = htbl((0, 0, 2, 1, "연차일수 x"), (0, 1, 1, 1, "단시간"), (0, 2, 2, 1, "x 8시간"), (1, 1, 1, 1, "통상"))
    done = run(hwpx(hp(hrun(htbl((0, 0, 1, 1, "산식"), (0, 1, 1, 1, hp(hrun(inner))))))), "hwpx", LIMITS)
    assert done.markdown.splitlines()[0] == "| 산식 | 연차일수 x 단시간 x 8시간 통상 |"
