"""PDF → 글: 줄 잇기, 머리글 빼기, 표, 의심되는 쪽 알리기."""
import time

import pytest
from convert_files import grid, lines, merged_sides, pdf, sideways, text, words

from rag_pipeline.convert.blocks import Block, Cell
from rag_pipeline.convert.errors import ConvertError, Limits
from rag_pipeline.convert.pdf_lines import Line, join_lines
from rag_pipeline.convert.pdf_tables import PageTable, join_tables
from rag_pipeline.convert.read import run as convert
from rag_shared.cleanse import mask_pii

LIMITS = Limits(max_pages=5, timeout_seconds=60)
FULL = "이 조문의 글은 오른쪽 끝까지 꽉 차서 다음 줄로 이어지는 글이고 그 폭은 모든 줄에서 같다가"  # 한 줄의 폭


def read(*pages):
    done = convert(pdf(*pages), "pdf", LIMITS)
    return done.markdown, tuple(code.removeprefix("WARN:CONVERT_") for code in done.warnings)


def failure(data):
    with pytest.raises(ConvertError) as e:
        convert(data, "pdf", LIMITS)
    return e.value.code.removeprefix("DATA:CONVERT_")


def test_wrapped_lines_join_and_items_do_not():
    found, codes = read(lines("제1조(목적)", FULL, "계속된다.", "1. 서울", "2. 부산", "가. 대구", "① 항", "제2조(정의) 여비란"))
    assert found.split("\n\n") == ["### 제1조(목적)", f"{FULL} 계속된다.", "1. 서울", "2. 부산", "가. 대구", "① 항", "### 제2조(정의)", "여비란\n"]
    assert codes == ()


def test_numbers_across_lines_join_only_over_a_hyphen():
    pad = lambda s: FULL[:len(FULL) - len(s) // 2 - 1] + s  # noqa: E731  숫자로 끝나는 꽉 찬 줄
    found, _ = read(lines(pad("010-1234-"), "5678 로 연락한다.", FULL[:30] + " 010-1234", "-5678 이다.", pad("100분의 5"), "16. 장비 유지", pad("120,000"), "90,000"))
    assert "010-1234-5678 로" in found and "010-1234-5678 이다." in found
    assert "100분의 5\n\n16. 장비" in found and "120,000\n\n90,000" in found


def test_amounts_in_a_list_and_a_column_of_numbers_stay():
    found, _ = read(lines("1. 서울: 120,000", "2. 부산: 90,000", "2024", "2025", "2026"))
    assert found.split() == ["1.", "서울:", "120,000", "2.", "부산:", "90,000", "2024", "2025", "2026"]


def test_running_heads_and_page_numbers_go_but_articles_stay():
    pages = [text(60, 800, "여비 규정집") + lines(f"제{n}조(조문{n}) 한도는 {n}만원이다.", "그 밖은 따로 정한다.", top=700) + text(280, 40, f"- {n} -") for n in range(1, 5)]
    found, codes = read(*pages)
    assert "규정집" not in found and "- 1 -" not in found and found.count("### ") == 4 and found.count("그 밖은 따로 정한다.") == 4
    assert codes == ("MARGIN_LINE:8",)
    left_out = convert(pdf(*pages), "pdf", LIMITS).left_out
    assert left_out.count("여비 규정집") == 4 and "- 1 -" in left_out and "한도" not in left_out


def test_tables_keep_rows_merges_and_open_sides():
    rows = [["구분", "한도", "비고"], ["서울", "12만원", "평일"], ["부산", "9만원", "주말"]]
    for sides in (True, False):
        found, codes = read(lines("제1조(여비)", "아래 표와 같다.") + grid(60, 600, [80, 80, 80], rows, sides=sides) + text(60, 500, "끝"))
        assert found.split("\n\n")[2:] == ["| 구분 | 한도 | 비고 |\n| --- | --- | --- |\n| 서울 | 12만원 | 평일 |\n| 부산 | 9만원 | 주말 |", "끝\n"], sides
        assert codes == ()


@pytest.mark.parametrize("x", [60, 60.4, 60.9, 61.3])
def test_text_printed_twice_to_look_bold_is_read_once(x):
    twice = "제1조(목적) 이 규정은"
    assert read(text(x, 700, twice) + text(x + 0.7, 700.6, twice))[0] == "### 제1조(목적)\n\n이 규정은\n"


def test_a_box_around_text_is_not_a_table():
    found, _ = read(grid(50, 780, [400], [["제1조(목적) 이 규정은"]]))
    assert found == "### 제1조(목적)\n\n이 규정은\n"


def test_suspicious_pages_are_reported_with_numbers():
    body = lines("제1조(목적) 이 규정은 여비를 정한다.", "제2조(한도) 한도는 5만원이다.")
    found, codes = read(body, ("", (595, 842), []), (body.replace("60 7", "61 6"), None, [("Widget", "120만원"), ("FreeText", "정정 90만원"), ("Widget", " ")]), (body.replace("60 7", "61 5"), (595, 842), []),
                        "".join(text(50, 760 - i * 16, f"왼쪽 {i}번 글이다") + text(330, 760 - i * 16, f"오른쪽 {i}번 글이다") for i in range(9)))
    assert codes == ("FILLED_FIELD:2:p3", "OCR_LAYER:1:p4", "TWO_COLUMNS:1:p5", "UNREAD_PAGE:1:p2")
    assert found.count("제1조(목적)") == 3


def test_scanned_and_empty_files_fail():
    assert failure(pdf(("", (595, 842), []), ("", (595, 842), []))) == "SCANNED"
    assert failure(pdf("", "")) == "EMPTY"


def test_unknown_glyphs_fail_by_page_or_are_reported():
    good = lines(*(f"제{n}조(조문{n}) 이 조문은 {n}만원을 한도로 한다." for n in range(1, 9)))
    assert failure(pdf(good, good, text(60, 760, "글자 표가 없는 글꼴로 쓴 한 쪽의 글이다", font="CID"))) == "UNREADABLE_FONT"
    found, codes = read(good + text(60, 500, "1박 ") + text(90, 500, "십", font="CID") + text(110, 500, "만원"))
    assert "1박 \ufffd 만원" in found and codes == ("UNREADABLE:1:p1",)
    found, codes = read(good + text(60, 500, "ㅁ", font="CID") + text(75, 500, "서울"))
    assert "- 서울" in found and codes == ("BULLET:1:p1",)


def test_page_limit_and_broken_files():
    assert failure(pdf(*[lines("가")] * 6)) == "TOO_MANY_PAGES"
    assert failure(b"%PDF-1.7\n" + b"x" * 100) == "BROKEN"


# ---- 머리글과 줄 잇기

def test_forms_on_pages_in_a_row_keep_their_titles():
    pages = [text(60, 800, f"[별지 제{n}호 서식]") + lines(f"신청서 {n}", "신청인의 성명과 소속을 적는다.", top=700) for n in range(1, 4)]
    found, codes = read(*pages)
    assert [line for line in found.splitlines() if line.startswith("#")] == [f"## 별지 제{n}호 서식" for n in (1, 2, 3)] and codes == ()


def test_amounts_at_the_top_of_pages_are_not_running_heads():
    pages = [text(60, 800, f"{n}호봉 {2100 + n * 37},000원") + text(60, 784, f"한도는 {n * 10}만원") + lines("그 밖의 글", top=600) for n in range(1, 5)]
    found, codes = read(*pages)
    assert all(f"{n}호봉 {2100 + n * 37},000원" in found and f"한도는 {n * 10}만원" in found for n in range(1, 5)) and codes == ()


def test_a_line_must_come_three_times_at_one_height_to_be_a_running_head():
    body = lines("본문의 글이다.", top=600)
    assert read(text(60, 800, "여비 규정") + body, text(60, 800, "여비 규정") + body, body)[0].count("여비 규정") == 2
    found, codes = read(*(text(60, 800 - n * 12, "여비 규정") + body for n in range(4)))
    assert found.count("여비 규정") == 4 and codes == ()


@pytest.mark.parametrize("title", ["[붙임 {}]", "<별첨 {}>", "[서식 {}]", "<양식 {}호>", "[첨부 {}] 신청서", "부록 {}", "[참고 {}]", "붙 임 제{}호"])
def test_other_numbered_forms_keep_their_titles_too(title):
    found, codes = read(*(text(60, 800, title.format(n)) + lines("신청인의 성명과 소속을 적는다.", top=700) for n in range(1, 5)))
    assert all(title.format(n) in found for n in range(1, 5)) and codes == ()


@pytest.mark.parametrize("title", ["서식 1 여비 규정", "[붙임 1] 출장 신청서"])
def test_a_numbered_form_repeated_on_its_pages_keeps_the_first(title):
    pages = ["앞 조문의 글이다.", *(f"{n}쪽의 본문은 이렇게 적는다." for n in "가나다라")]
    found, codes = read(*((text(60, 815, title) if i else "") + lines(page, top=700) for i, page in enumerate(pages)))
    assert found.count(title) == 1 and found.index(pages[0]) < found.index(title) < found.index(pages[1])
    assert all(page in found for page in pages) and codes == ("MARGIN_LINE:3",)


ENDLESS = "제3조(여비) 출장하는 사원에게 지급하는 여비의 금액과 방법 그리고 정산하는 절차는"


@pytest.mark.parametrize("line", ["[별표 1] 기준에 의하여 직급과 출장지와 출장 일수에 따라 지급하되 그 하루의 금액이", "별표 1 기준에 의하여 직급과 출장지와 출장 일수에 따라 지급하되 그 하루의 금액이", "[별지 제2호 서식] 신청서를 작성하여 소속 부서의 장에게 낸 다음 경영지원팀의 확인을 받고 금액이", "<별표 2> 여비 지급표에서 직급과 출장지와 출장 일수에 따라 정하는 하루의 금액이"])
def test_a_sentence_going_on_with_a_form_name_is_not_cut(line):
    found, _ = read(lines(ENDLESS, line, "10만원을 넘으면 대표이사의 승인을 받는다."))
    assert "## 별" not in found and f"절차는 {line} 10만원을" in found


@pytest.mark.parametrize("line", ["[별지 제1호 서식]", "<별지 제1호 서식> <개정 2018. 1. 18.>", "[별표 1]"])
def test_a_form_name_alone_is_a_title_even_after_an_endless_line(line):
    assert "\n## 별" in read(lines(ENDLESS, line, "성명을 적는다."))[0]


UNFINISHED = "휴가를 쓰려는 사람은 그 까닭과 기간을 적은 신청서를 소속 부서의 장에게 내되 취업규칙"


@pytest.mark.parametrize("line", ["제15조(연차휴가) 기준에 따라 휴가를 시작하는 날의 사흘 전까지 전자결재로", "제2장 근로시간에서 정한 바에 따라 휴가를 시작하는 날의 사흘 전까지 전자결재로",
                                  "제2조(정의) 각 호에 따라 휴가를 시작하는 날의 사흘 전까지 전자결재로 신청서를", "제9장 휴가 기준에 따라 휴가를 시작하는 날의 사흘 전까지 전자결재로 신청서를"])
def test_a_sentence_going_on_with_an_article_or_chapter_is_not_cut(line):
    found, _ = read(lines("제3장 휴가", "제7조(신청) 휴가는 다음과 같이 신청한다.", UNFINISHED, line, "신청서를 낸다.", "제8조(승인) 부서의 장이 승인한다."))
    assert [title for title in found.splitlines() if title.startswith("#")] == ["## 제3장 휴가", "### 제7조(신청)", "### 제8조(승인)"]
    assert f"취업규칙 {line} 신청서를 낸다." in found


@pytest.mark.parametrize("title", ["제8조(승인) 부서의 장이", "제7조의2(취소) 부서의 장이", "제1조(시행일) 이 규정은", "제4장 급여", "제12조(급여)", "부칙 <2020. 1. 1.> 이 규정은"])
def test_a_title_after_an_item_without_a_full_stop_is_a_title(title):
    found, _ = read(lines("제3장 휴가", "제7조(신청) 휴가는 다음과 같이 신청한다.", "3. 그 밖에 대표이사가 휴가를 쓰는 데에 필요하다고 인정하여 따로 정하는 서류와 그에 관한 사항", title, "따로 정한다."))
    assert found.count("#") == (8 if "조" in title else 7) and "사항\n\n#" in found


def test_a_line_is_as_big_as_most_of_its_letters():
    first = lines(ENDLESS)
    mixed = text(60, 744, "[별표 1]", size=11.5) + text(150, 744, "기준에 의하여 직급과 출장지와 출장 일수에 따라 지급하되 그 금액이")
    assert "## 별" not in read(first + mixed)[0]


def test_a_bigger_title_on_the_next_page_after_an_endless_line_is_a_title():
    note = lines("※ 직제 및 정원규정 제7조 직원 채용시 일반직 4급부터 6급까지 시험과목을 준용")
    assert "\n## 별표 3 면접시험\n" in read(note, text(60, 760, "[별표 3] 면접시험", size=11) + lines("주제발표와 토론", top=740))[0]


def test_a_form_title_after_a_finished_sentence_is_a_title():
    assert "\n## 별표 1 여비 지급표\n" in read(lines(ENDLESS + " 따로 정한다.", "[별표 1] 여비 지급표", "서울은 12만원"))[0]


def test_a_centred_supplement_title_does_not_swallow_the_next_line():
    found, _ = read(lines(FULL) + text(270, 700, "부 칙") + text(60, 684, "이 정관은 1981년 9월 1일부터 시행한다.") + text(270, 640, "제2장 회의") + text(60, 624, "이사회는 둔다."))
    assert found.split("\n\n")[1:] == ["## 부칙", "이 정관은 1981년 9월 1일부터 시행한다.", "## 제2장 회의", "이사회는 둔다.\n"]


@pytest.mark.parametrize("item", ["VI. 위반 시 제재", "‣ 한국어로", "1-4 회계", "➁ 기안은", "ㅇ 원칙은"])
def test_items_on_the_next_line_are_not_joined(item):
    full, following = (Line(s, 60, 560, top, top + 10, 10, True) for s, top in ((FULL, 100), (item, 114)))
    assert [block.text for block in join_lines([[full, following]])] == [FULL, item]


# ---- 글자

def test_lines_without_space_characters_still_have_words():
    sentence = "이 정관은 허가를 받은 날로부터 시행한다."
    found, _ = read(lines("제1조(목적) 이 규정은 여비를 정한다.") + words(60, 700, sentence, 0.45) + text(60, 660, "제3조 다음의") + words(130, 660, "말을 이 규정에서 쓴다.", 0.45))
    assert sentence in found and "말을 이 규정에서 쓴다." in found


def test_gaps_that_are_not_between_words_stay_closed():
    spread = "".join(text(60 + i * 14, 700, c) for i, c in enumerate("기록물등록대장"))
    number = "".join(text(x, 660, s) for x, s in ((60, "위 "), (80, "제"), (92.5, "3"), (105, "항과 같다")))
    found, _ = read(spread + number)
    assert found == "기록물등록대장\n\n위 제3항과 같다\n"


def test_a_space_printed_over_a_letter_does_not_cut_the_word():
    found, _ = read(text(60, 700, "소비자는 다음을") + text(60, 700, " ") + text(61, 700, " "))
    assert found == "소비자는 다음을\n"


def test_sideways_text_is_left_out_and_reported():
    found, codes = read(lines("제1조(한도) 별표와 같다.") + sideways(400, 300, "12만원"))
    assert found == "### 제1조(한도)\n\n별표와 같다.\n" and codes == ("ROTATED:4:p1",)
    assert read((sideways(400, 300, "한도는 12만원"), None, [], "/Rotate 90")) == ("한도는 12만원\n", ())


@pytest.mark.parametrize("over", [0.7, 2, 4])
def test_a_title_printed_twice_further_apart_is_read_once(over):
    assert read(text(60, 700, "전자상거래 지침") + text(60 + over, 700, "전자상거래 지침"))[0] == "전자상거래 지침\n"
    assert read(text(60, 700, "각각 하하"))[0] == "각각 하하\n"


# ---- 표

def test_a_table_without_sides_keeps_its_merged_outer_columns():
    found, codes = read(merged_sides(60, 700))
    assert found.splitlines() == ["| 구분 | 품목 | 비고 |", "| --- | --- | --- |", "| 금지 | 담배 | 판매 금지 |", "| 금지 | 의약품 | 판매 금지 |"] and codes == ()


def test_text_beside_a_table_is_reported():
    found, codes = read(grid(60, 700, [80, 80], [["구분", "한도"], ["서울", "12만원"]]) + text(300, 670, "표 밖의 글"))
    assert "표 밖의 글" in found and codes == ("TEXT_BESIDE_TABLE:1:p1",)


def test_numbers_broken_inside_a_cell_are_joined_and_masked():
    phone = text(203, 636, "010-1234-") + text(203, 622, "5678")
    found, _ = read(grid(60, 700, [140, 140], [["성명", "전화"], ["", ""]], height=50) + phone)
    assert "010-1234-5678" in found and "5678" not in mask_pii(found)[0]


def test_a_table_going_on_to_the_next_page_is_one_table():
    head = ["사무", "담당", "팀장"]
    first, second = grid(60, 100, [80, 80, 80], [head, ["여비", "O", ""]]), grid(60, 800, [80, 80, 80], [head, ["구매", "", "O"]])
    found, _ = read(first, second)
    assert found.splitlines() == ["| 사무 | 담당 | 팀장 |", "| --- | --- | --- |", "| 여비 | O |  |", "| 구매 |  | O |"]
    assert read(first, grid(60, 800, [80, 90, 80], [head, ["구매", "", "O"]]))[0].count("| 사무 |") == 2  # 열의 자리가 다르면 다른 표


def test_a_table_that_ends_before_the_page_does_is_not_joined():
    pay, course = [["직급", "금액"], ["사원", "3만원"]], [["교육명", "시간"], ["안전 교육", "8시간"]]
    assert read(grid(60, 700, [80, 80], pay), grid(60, 800, [80, 80], course))[0].count("| --- |") == 2
    middle = grid(60, 760, [80, 80], [["직급", "금액"], *([f"{n}급", "3만원"] for n in range(33))])  # 쪽 끝까지 찬 뒤 다음 쪽에서 끝남
    found, _ = read(middle, grid(60, 800, [80, 80], [["직급", "금액"], ["임원", "9만원"]]), grid(60, 800, [80, 80], course))
    assert found.count("| --- |") == 2 and "| 임원 | 9만원 |\n\n| 교육명 | 시간 |" in found


def test_a_table_over_hundreds_of_pages_takes_no_time():
    pages = [[PageTable(1.0, [1.0, 2.0], [Cell(row, column, 1, 1, [Block(f"{page} {row}" if row else "머리")]) for row in range(40) for column in range(2)])] for page in range(600)]
    started = time.monotonic()
    (joined,), *others = join_tables(pages)
    assert joined.cells[-1].row == 39 * 600 and not any(others) and time.monotonic() - started < 2


def test_articles_in_a_table_over_two_pages_are_split():
    rows = [["조문", "해설"], ["제1조(목적) 여비를 정한다", "취지"], ["제2조(정의) 여비란", "뜻"], ["제3조(한도) 5만원", "금액"]]
    found, _ = read(grid(60, 100, [200, 100], rows[:3]), grid(60, 800, [200, 100], [rows[0], rows[3]]))
    assert [line for line in found.splitlines() if line.startswith("#")] == ["### 제1조(목적)", "### 제2조(정의)", "### 제3조(한도)"]
    assert "5만원" in found and "[해설] 금액" in found


# ---- 깨진 파일과 스캔본

def test_memory_errors_wrapped_by_the_tool_come_out(monkeypatch):
    def broken(*_, **__):
        try:
            raise MemoryError
        except MemoryError as e:
            raise ValueError(e) from None
    monkeypatch.setattr("rag_pipeline.convert.pdf.pdfplumber.open", broken)
    with pytest.raises(MemoryError):
        convert(pdf(lines("가")), "pdf", LIMITS)


@pytest.mark.parametrize("note", ["<< /Type /Annot /Subtype /FreeText /Contents (memo) >>", "<< /Type /Annot /Subtype /FreeText /Contents <feffac00d800> /Rect [1 1 9 9] >>",
                                  "<< /Type /Annot /Subtype /Link /Rect [1 1 9 9] /A << /URI <feffd800> >> >>"])
def test_a_broken_note_does_not_throw_the_file_away(note):
    found, codes = read((lines("제1조(목적) 이 규정은"), None, [note]))
    assert found == "### 제1조(목적)\n\n이 규정은\n" and codes == (() if "Link" in note else ("FILLED_FIELD:1:p1",))


def test_a_scan_with_only_a_stamp_is_a_scan():
    assert failure(pdf(*[(text(200, 20, "대외비 문서번호 2026-17 본 문서를 복사하지 말 것"), (595, 842), [])] * 5)) == "SCANNED"


@pytest.mark.parametrize("stamps", [["사본"], ["대외비", "대외비"], ["제12호", "2026. 1. 1."], ["사본", "", "대외비"]])
def test_a_short_scan_with_a_stamp_is_a_scan(stamps):
    assert failure(pdf(*((text(200, 400, stamp) if stamp else "", (595, 842), []) for stamp in stamps))) == "SCANNED"


def test_a_page_with_words_among_scans_and_a_one_line_file_are_read():
    found, codes = read((text(200, 400, "사본"), (595, 842), []), lines("제1조(목적) 이 규정은 여비를 정한다."))
    assert "여비를 정한다." in found and codes == ("UNREAD_PAGE:1:p1",)
    assert read(lines("공고")) == ("공고\n", ())


def test_a_spread_title_is_not_two_columns():
    page = "".join(text(200, 780 - i * 40, "부") + text(380, 780 - i * 40, "칙") + text(60, 764 - i * 40, "이 정관은 시행한다.") for i in range(9))
    assert not any(code.startswith("TWO_COLUMNS") for code in read(page)[1])
