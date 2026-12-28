"""장 · 조 제목과 Markdown. 결과는 Markdown 이 아니라 조각의 본문으로 봄(제목 줄은 조각에 들어가지 않음)."""
import time

import pytest
from fakes import SIZES

from rag_pipeline.convert.blocks import Block, plain
from rag_pipeline.convert.errors import Notices
from rag_pipeline.convert.headings import ATTACHED, find_heading
from rag_pipeline.convert.markdown import write
from rag_shared.chunk_split import merge_sections


def written(*blocks):
    notices = Notices()
    done = write([Block(b) if isinstance(b, str) else b for b in blocks], notices)
    return done.markdown, notices.codes()


def sections(*blocks):
    return dict(merge_sections(written(*blocks)[0], SIZES))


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


@pytest.mark.parametrize("line, title, rest", [
    ("[별표 1]", "별표 1", ""), ("<별지제1호서식><개정2018.01.18.>", "별지제1호서식", "<개정2018.01.18.>"),
    ("【별지 제1호 서식】 (제7조 제3항 관련)", "별지 제1호 서식 (제7조 제3항 관련)", ""), ("[별지제1호서식]-심의의결서", "별지제1호서식 -심의의결서", ""),
    ("[별표 3] 면접시험(일반면접)用", "별표 3 면접시험(일반면접)用", ""), ("<별지 제1호서식＞", "별지 제1호서식", ""), ("〔별표 5의2〕", "별표 5의2", ""),
    ("[별표1]<개정 2019. 3. 1.> 여비 지급표", "별표1", "<개정 2019. 3. 1.> 여비 지급표"), ("[별지 제1-1호 서식]", "별지 제1-1호 서식", ""),
    ("별지 1.", "별지 1.", ""), ("별표 (제6조 관련)", "별표 (제6조 관련)", ""), ("별지8호서식 질문지/답변서", "별지8호서식 질문지/답변서", ""), ("별표 2 여비 지급 기준표", "별표 2 여비 지급 기준표", "")])
def test_attached_tables_and_forms_get_their_own_title(line, title, rest):
    found = find_heading(line)
    assert (found.title, found.rest, found.level) == (title, rest, ATTACHED)


@pytest.mark.parametrize("line", [
    "<별표 1>과 같다. 단, 예외가 있다.", "[별표 4]에 의한 점수를 더한다.", "[별표 5의 2] 내지 [별표 5의 4]와 같다.", "[별지 제16호] 또는 전자문서", "<별표2>의 규정에 의한 금액",
    "별지 제15호 서식으로 그 반환 비용을 청구한다.", "[별표 1 참조]", "별도로 정한다", "별표", "별지 참고 자료", "별표 1에 따른 금액", "별표 1 기준에 따라 산정한 금액을",
    "별표 1과 별표 2", "[별표 1] 금액을 지급한다.", "별표 1 " + "가" * 50])
def test_words_about_a_table_are_not_titles(line):
    assert find_heading(line) is None


def test_the_table_after_the_supplement_is_not_cited_as_its_last_article():
    long = " 그 밖의 사항은 따로 정한다." * 30
    found = sections("제1장 총칙", "제1조(목적) 가" + long, "부칙", "제1조(시행일) 나" + long, "[별표 1] 여비 지급표 (제6조 관련)", Block(rows=(("구분", "한도"), ("서울", "12만원"))))
    assert "12만원" in found["별표 1 여비 지급표 (제6조 관련)"] and "12만원" not in found["부칙 > 제1조(시행일)"]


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


@pytest.mark.parametrize("line", ["부칙 개정 때에는 이사회의 승인을 얻는다.", "부칙 변경은 대표이사가 정한다", "부 칙 개정안은 사원에게 알린다."])
def test_sentences_about_the_supplement_are_not_titles(line):
    markdown, _ = written("제9조(개정) 이사회가 고친다.", line)
    assert markdown.count("#") == 3 and line in markdown


@pytest.mark.parametrize("line, title, rest", [
    ("부칙(2020. 1. 1.(제정)) 이 규정은 공포한 날부터 시행한다.", "부칙(2020. 1. 1.(제정))", "이 규정은 공포한 날부터 시행한다."),
    ("부칙 <제12호(2020. 1. 1.)> 경과한 뒤에 쓴다.", "부칙 <제12호(2020. 1. 1.)>", "경과한 뒤에 쓴다."),
    ("부칙 공포한 날부터 시행한다.", "부칙", "공포한 날부터 시행한다."), ("부칙 이 규정은 공포한 날부터 쓴다.", "부칙", "이 규정은 공포한 날부터 쓴다."), ("부칙 경과조치", "부칙", "경과조치")])
def test_the_supplement_keeps_its_date_and_its_body(line, title, rest):
    found = find_heading(line)
    assert (found.title, found.rest) == (title, rest)


def test_a_number_alone_takes_its_name_from_the_next_line():
    markdown, codes = written("제2장", "여비", "제3조", "(숙박비) 1박 12만원으로 한다.", "제4조", "일비", "1일 3만원")
    assert markdown.split("\n\n") == ["## 제2장 여비", "### 제3조(숙박비)", "1박 12만원으로 한다.", "### 제4조(일비)", "1일 3만원\n"]
    assert codes == ()


@pytest.mark.parametrize("line, title", [
    ("연차휴가는 15일로 함", None), ("신청서를 제출함", None), ("기간은 1년임", None), ("권한의 위임", "제5조(권한의 위임)"), ("제조물책임", "제5조(제조물책임)"),
    ("회사가 부담하는 책임", "제5조(회사가 부담하는 책임)"), ("회사 또는 대표자의 책임", "제5조(회사 또는 대표자의 책임)")])
def test_a_sentence_after_a_bare_number_is_not_its_name(line, title):
    text, codes = written(Block("제5조"), Block(line))
    assert text == (f"### {title}\n" if title else f"제5조\n\n{line}\n") and codes == (() if title else ("WARN:CONVERT_UNUSED_HEADING:1",))


def test_lines_that_look_like_titles_but_are_not_used_are_counted():
    assert written("제1조 목적", "이 규정은", "제10조에 따른 금액")[1] == ("WARN:CONVERT_UNUSED_HEADING:2",)


def test_a_line_break_inside_a_paragraph_starts_a_new_article():
    markdown, _ = written("제1조(목적)\n이 규정은 여비를 정한다.\n제2조(정의) 여비란 교통비다.")
    assert markdown.split("\n\n") == ["### 제1조(목적)", "이 규정은 여비를 정한다.", "### 제2조(정의)", "여비란 교통비다.\n"]


def test_table_of_contents_is_left_out_and_counted():
    body = ("제1조(목적) 이 규정은", "제2조(정의)", "여비란", "제3조(한도) 1박")
    for toc in (("목 차", "제1조(목적) ········ 3", "제2조(정의) ........ 4", "부칙 …… 9"), ("제1조(목적)", "제2조(정의)", "제3조(한도)"), ("제1조. 목적", "제2조. 정의", "제3조. 한도"), (Block("제1조(목적) 3", toc=True),)):
        markdown, codes = written(*toc, *body)
        assert markdown.count("### 제1조(목적)") == 1 and "··" not in markdown and ".." not in markdown
        assert codes == (f"WARN:CONVERT_TOC:{len(toc)}",)


@pytest.mark.parametrize("lines", [
    ("부장 ........ 150", "과장 ........ 120", "사원 ........ 90"), ("사원 …… 90", "과장 …… 120", "부장 …… 150"), ("서울 …… 50", "부산 …… 50", "대구 …… 50"),
    ("1. 숙박비 ........ 90", "2. 식비 ........ 120", "3. 일비 ........ 150", "1. 숙박비는 실비로 한다."), ("부장 …… 150", "사원 …… 200"), ("근로기준법 제2조 … 제10조, 제11조 … 30",), ("제3조(한도)     150",)])
def test_amounts_after_dots_are_not_a_table_of_contents(lines):
    markdown, codes = written("한도는 다음과 같다.", *lines, "단위는 천원이다.")
    assert all(number in markdown for line in lines for number in line.split()[-1:]) and codes == ()


def test_a_table_of_contents_without_a_title_is_known_by_its_names_in_the_body():
    toc = ("I. 목적 ........ 1", "제1조(정의) ........ 2", "3) 한도 ........ 2", "그림 차례 ........ 9")
    markdown, codes = written("규범", *toc, "1. 목적", "여비를 정한다.", "제1조(정의) 여비란 교통비다.", "한도", "5만원이다.")
    assert "...." not in markdown and codes == ("WARN:CONVERT_TOC:4",)


def test_dotted_lines_that_go_on_and_count_up_are_a_table_of_contents():
    toc = ("1. 총칙 ........ 3", "2. 여비 ........ 5", "제3장 부칙      7")
    markdown, codes = written("행동 규범", *toc, "1. 총칙", "이 규범은", "2. 여비", "실비로 한다.", "제3장 부칙")
    assert "...." not in markdown and codes == ("WARN:CONVERT_TOC:3",)
    markdown, codes = written("목차", "1. 총칙 ........ 3", "여러 줄에 걸친 이름", "2. 여비 ........ 5", "본문이다.", "본문이다.", "본문이다.", "한도 ........ 150")
    assert "한도 ........ 150" in markdown and codes == ("WARN:CONVERT_TOC:3",)


def test_a_few_titles_that_come_again_are_not_a_table_of_contents():
    markdown, codes = written("제1조(목적)", "제2조(정의)", "제1조(목적) 가", "제2조(정의) 나")
    assert markdown.count("### 제1조(목적)") == 2 and codes == ()


def test_markdown_signs_in_the_body_do_not_break_it():
    markdown, _ = written("# 제목처럼 보이는 줄", "| 표처럼 보이는 줄", Block(rows=(("가|나", "다"), ("1", "2"))))
    assert markdown == " # 제목처럼 보이는 줄\n\n\\| 표처럼 보이는 줄\n\n| 가\\|나 | 다 |\n| --- | --- |\n| 1 | 2 |\n"
    assert "제목처럼 보이는 줄" in sections("# 제목처럼 보이는 줄")["본문"]


def test_titles_inside_table_cells_are_not_split():
    markdown, codes = written(Block(rows=(("현행", "개정"), ("제3조(숙박비) 1박 10만원", "제3조(숙박비) 1박 12만원"))))
    assert "###" not in markdown and codes == ("WARN:CONVERT_HEADING_IN_TABLE:2",)


@pytest.mark.parametrize("line", ["가" + "." * 200_000 + "나", "가" + "…" * 200_000 + "나", "제1장" + " " * 200_000 + "x", "제1조" + " " * 200_000 + "x", "제1조" + "\t" * 200_000 + "x"])
def test_long_runs_of_dots_and_spaces_take_no_time(line):
    started = time.monotonic()
    written(line)
    assert time.monotonic() - started < 2


def test_unbreakable_hyphens_and_spaces_become_plain():
    assert plain("010\u20111234\u20115678\u00a0서울\u200b") == "010-1234-5678 서울"
