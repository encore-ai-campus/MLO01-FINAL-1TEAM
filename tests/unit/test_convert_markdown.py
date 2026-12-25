"""장 · 조 제목과 Markdown. 결과는 Markdown 이 아니라 조각의 본문으로 봄(제목 줄은 조각에 들어가지 않음)."""
import pytest

from rag_pipeline.convert.blocks import Block, Cell, plain, table
from rag_pipeline.convert.errors import Notices
from rag_pipeline.convert.headings import find_heading
from rag_pipeline.convert.markdown import write
from rag_shared.chunk_split import merge_sections


def written(*blocks):
    notices = Notices()
    done = write([Block(b) if isinstance(b, str) else b for b in blocks], notices)
    return done.markdown, notices.codes()


def sections(*blocks):
    return dict(merge_sections(written(*blocks)[0]))


@pytest.mark.parametrize("line, title, rest", [
    ("제1조(목적) 이 규정은 여비 기준을 정한다.", "제1조(목적)", "이 규정은 여비 기준을 정한다."),
    ("제1조(목적)이 규정은 여비 기준을 정한다.", "제1조(목적)", "이 규정은 여비 기준을 정한다."),
    ("제 3 조 [숙박비] ① 1박 12만원", "제3조(숙박비)", "① 1박 12만원"),
    ("제3조의2【교 통 비】", "제3조의2(교통비)", ""),
    ("제18조(물질안전보건자료(MSDS) 교육) 해마다 한다.", "제18조(물질안전보건자료(MSDS) 교육)", "해마다 한다."),
    ("제5조 삭제 <2020. 1. 1.>", "제5조(삭제)", "<2020. 1. 1.>"),
    ("제2조. 이사회의 구성", "제2조. 이사회의 구성", ""),
    ("제1장 총  칙", "제1장 총칙", ""), ("제2장. 여비", "제2장. 여비", ""), ("제1장: 총칙", "제1장: 총칙", ""), ("제3장의2 특례", "제3장의2 특례", ""),
    ("부  칙 <2020. 1. 1.>", "부칙 <2020. 1. 1.>", ""), ("부칙", "부칙", ""), ("부 칙(시행일)", "부칙(시행일)", ""),
    ("부칙(2026. 1. 1.) 이 규정은 공포한 날부터 시행한다.", "부칙(2026. 1. 1.)", "이 규정은 공포한 날부터 시행한다."),
    ("부칙 <직제규정 제739호, 2020. 1. 1.> 이 규정은", "부칙 <직제규정 제739호, 2020. 1. 1.>", "이 규정은"),
    ("부칙 제12호 2020. 1. 1.", "부칙 제12호 2020. 1. 1.", ""), ("부칙 2020년 1월 1일부터 시행한다.", "부칙", "2020년 1월 1일부터 시행한다."),
    ("부칙 제1조(시행일) 이 규정은", "부칙", "제1조(시행일) 이 규정은"),
    ("제1장 총칙 제1조(목적) 이 규정은", "제1장 총칙", "제1조(목적) 이 규정은"),
])
def test_only_the_title_is_taken(line, title, rest):
    found = find_heading(line)
    assert (found.title, found.rest) == (title, rest)


@pytest.mark.parametrize("line", [
    "제3조(숙박비)의 한도를 넘는 금액은 대표이사가 정한다.", "제12조 (주주명부)는 사채발행의 경우에 준용한다.", "제34조의3(신고), 제60조(보고)를 준용한다.",
    "제5조(출장) 및 제6조(정산)에 따라 지급한다.", "제7조(한도) 제2항에 따른 금액", "제10조에 따른 여비", "제1조 목적", "제2장에 따라 지급한다.",
    "제2장 및 제3장의 규정은 준용한다.", "부칙 제2조에 따른 경과조치는 다음과 같다.", "부칙에 따른 경과조치", "부칙 및 별표의 금액", "부칙(제3호)의 규정에 따라", "제1항의 금액"])
def test_sentences_citing_an_article_are_not_titles(line):
    assert find_heading(line) is None


def test_article_body_stays_in_the_chunk():
    long = " 그 밖의 사항은 따로 정한다." * 30
    found = sections("제1장 총칙", "제1조(목적) 이 규정은 여비를 정한다." + long, "제2조(정의)", "여비란 교통비다." + long, "제3조(한도)의 금액은 다르다.")
    assert found["제1장 총칙 > 제1조(목적)"].startswith("이 규정은 여비를 정한다.")
    assert found["제1장 총칙 > 제2조(정의)"].startswith("여비란 교통비다.") and "제3조(한도)의 금액은 다르다." in found["제1장 총칙 > 제2조(정의)"]


def test_levels_stack_and_supplement_starts_over():
    markdown, _ = written("제1편 총칙", "제1장 통칙", "제1절 목적", "제1조(목적) 가", "제2장 정의", "제2조(정의) 나", "부칙", "제1조(시행일) 다")
    assert [line for line in markdown.splitlines() if line.startswith("## ")] == [
        "## 제1편 총칙", "## 제1편 총칙 · 제1장 통칙", "## 제1편 총칙 · 제1장 통칙 · 제1절 목적", "## 제1편 총칙 · 제2장 정의", "## 부칙"]


def test_the_start_date_written_beside_the_supplement_stays_in_the_chunk():
    found = sections("제1조(목적) 이 규정은 여비를 정한다.", "부칙(2026. 1. 1.) 이 규정은 공포한 날부터 시행한다.")
    assert found["부칙(2026. 1. 1.)"] == "이 규정은 공포한 날부터 시행한다."


def test_a_number_alone_takes_its_name_from_the_next_line():
    markdown, codes = written("제2장", "여비", "제3조", "(숙박비) 1박 12만원으로 한다.", "제4조", "일비", "1일 3만원")
    assert markdown.split("\n\n") == ["## 제2장 여비", "### 제3조(숙박비)", "1박 12만원으로 한다.", "### 제4조(일비)", "1일 3만원\n"]
    assert codes == ()


def test_lines_that_look_like_titles_but_are_not_used_are_counted():
    assert written("제1조 목적", "이 규정은", "제10조에 따른 금액")[1] == ("WARN:CONVERT_UNUSED_HEADING:2",)


def test_a_line_break_inside_a_paragraph_starts_a_new_article():
    markdown, _ = written("제1조(목적)\n이 규정은 여비를 정한다.\n제2조(정의) 여비란 교통비다.")
    assert markdown.split("\n\n") == ["### 제1조(목적)", "이 규정은 여비를 정한다.", "### 제2조(정의)", "여비란 교통비다.\n"]


def test_table_of_contents_is_left_out_and_counted():
    body = ("제1조(목적) 이 규정은", "제2조(정의)", "여비란", "제3조(한도) 1박")
    for toc in (("목 차", "제1조(목적) ········ 3", "제2조(정의) ........ 4", "부칙 …… 9"), ("제1조(목적)", "제2조(정의)", "제3조(한도)"), (Block("제1조(목적) 3", toc=True),)):
        markdown, codes = written(*toc, *body)
        assert markdown.count("### 제1조(목적)") == 1 and "··" not in markdown and ".." not in markdown
        assert codes == (f"WARN:CONVERT_TOC:{len(toc)}",)


def test_markdown_signs_in_the_body_do_not_break_it():
    markdown, _ = written("# 제목처럼 보이는 줄", "| 표처럼 보이는 줄", Block(rows=(("가|나", "다"), ("1", "2"))))
    assert markdown == " # 제목처럼 보이는 줄\n\n\\| 표처럼 보이는 줄\n\n| 가\\|나 | 다 |\n| --- | --- |\n| 1 | 2 |\n"
    assert "제목처럼 보이는 줄" in sections("# 제목처럼 보이는 줄")["본문"]


def test_titles_inside_table_cells_are_not_split():
    markdown, codes = written(Block(rows=(("현행", "개정"), ("제3조(숙박비) 1박 10만원", "제3조(숙박비) 1박 12만원"))))
    assert "###" not in markdown and codes == ("WARN:CONVERT_HEADING_IN_TABLE:2",)


def cell(row, column, text, rows=1, columns=1):
    return Cell(row, column, rows, columns, [Block(text)])


def test_merged_cells_repeat_their_value_and_grid_only_columns_go():
    found = table([cell(0, 0, "구분"), cell(0, 1, "한도", columns=3), cell(1, 0, "숙박", rows=2), cell(1, 1, "서울"), cell(1, 2, "12만", columns=2), cell(2, 1, "그 밖"), cell(2, 2, "9만", columns=2)])
    assert found[0].rows == (("구분", "한도", "한도"), ("숙박", "서울", "12만"), ("숙박", "그 밖", "9만"))


def test_a_table_of_one_cell_becomes_paragraphs():
    blocks = [Block("제1조(목적) 가"), Block("제2조(정의) 나")]
    assert table([Cell(0, 0, 1, 1, blocks)]) == blocks


def test_unbreakable_hyphens_and_spaces_become_plain():
    assert plain("010\u20111234\u20115678\u00a0서울\u200b") == "010-1234-5678 서울"
