"""PDF → 글: 줄 잇기, 머리글 빼기, 표, 의심되는 쪽 알리기."""
import pytest
from convert_files import grid, lines, pdf, text

from rag_pipeline.convert.errors import ConvertError, Limits
from rag_pipeline.convert.pdf_lines import Line, join_lines
from rag_pipeline.convert.read import run as convert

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


def test_a_centred_supplement_title_does_not_swallow_the_next_line():
    found, _ = read(lines(FULL) + text(270, 700, "부 칙") + text(60, 684, "이 정관은 1981년 9월 1일부터 시행한다.") + text(270, 640, "제2장 회의") + text(60, 624, "이사회는 둔다."))
    assert found.split("\n\n")[1:] == ["## 부칙", "이 정관은 1981년 9월 1일부터 시행한다.", "## 제2장 회의", "이사회는 둔다.\n"]


@pytest.mark.parametrize("item", ["VI. 위반 시 제재", "‣ 한국어로", "1-4 회계", "➁ 기안은", "ㅇ 원칙은"])
def test_items_on_the_next_line_are_not_joined(item):
    full, following = (Line(s, 60, 560, top, top + 10, 10, True) for s, top in ((FULL, 100), (item, 114)))
    assert [block.text for block in join_lines([[full, following]])] == [FULL, item]
