"""표: 합친 칸, 여러 줄 머리, 첫 줄의 별표 제목. 파일에서 조각의 본문까지."""
import time

import pytest
from convert_files import docx, hp, hrun, htbl, hwpx, p, tbl, tc
from fakes import SIZES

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


@pytest.mark.parametrize("lead", ["품목 {}", "제{}조(이름) 글"])
def test_a_long_table_takes_no_time(lead):
    cells = [cell(row, column, lead.format(row) if column == 0 else "12만원") for row in range(3000) for column in range(5)]
    started = time.monotonic()
    assert table(cells)
    assert time.monotonic() - started < 2


def test_every_chunk_of_a_long_table_knows_whose_column_it_is():
    rows = tuple((f"업무{i}", f"{i}번째 세부 사항을 자세히 적은 글", "", "○", "") for i in range(80))
    chunks = [chunk for _, body in merge_sections(read(*HEAD, *rows)[0], SIZES) for chunk in split_block(body, SIZES) if "○" in chunk]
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
    form = tc(p("[별지 2]") + p("출석통지서"), '<w:gridSpan w:val="2"/>')
    assert "## 별지 2 출석통지서" in read((form,), ("성명", "소속"))[0]
    markdown, _ = read((span("[별표 1]에 따른 금액", 2),), ("서울", "12만"))
    assert "##" not in markdown and "| [별표 1]에 따른 금액 |" in markdown


def test_a_table_inside_a_cell_is_written_once():
    inner = htbl((0, 0, 2, 1, "연차일수 x"), (0, 1, 1, 1, "단시간"), (0, 2, 2, 1, "x 8시간"), (1, 1, 1, 1, "통상"))
    done = run(hwpx(hp(hrun(htbl((0, 0, 1, 1, "산식"), (0, 1, 1, 1, hp(hrun(inner))))))), "hwpx", LIMITS)
    assert done.markdown.splitlines()[0] == "| 산식 | 연차일수 x 단시간 x 8시간 통상 |"


# ---- 조문이 든 표

def article(number, title, body=""):
    return f"제{number}조({title}) {body}".strip()


def two(*texts):
    return tc("".join(p(text) for text in texts))


ONE, TWO, THREE = article(1, "목적", "이 규칙은 목적을 정한다."), article(2, "범위", "모든 사원에게 쓴다."), article(3, "정의", "사원이란 다음과 같다.")


@pytest.mark.parametrize("rows, wanted", [
    ((("취업규칙(안)", "(작성시 착안사항)"), ("", ""), ("제1장 총칙", "총칙 관련 설명"), (ONE, "[필수] 목적을 적음"), (TWO, two("ㄴ", "ㄴㄴ")), (THREE, "")),
     ["취업규칙(안) · (작성시 착안사항)", "## 제1장 총칙", "[작성시 착안사항] 총칙 관련 설명", "### 제1조(목적)", "이 규칙은 목적을 정한다.", "[작성시 착안사항] [필수] 목적을 적음",
      "### 제2조(범위)", "모든 사원에게 쓴다.", "[작성시 착안사항] ㄴ", "[작성시 착안사항] ㄴㄴ", "### 제3조(정의)", "사원이란 다음과 같다."]),
    ((("규칙", "설명"), (ONE, "ㄱ"), (two(TWO, THREE), "ㄴ"), (article(4, "차별금지", "라."), "ㄷ")),
     ["규칙 · 설명", "### 제1조(목적)", "이 규칙은 목적을 정한다.", "[설명] ㄱ", "### 제2조(범위)", "모든 사원에게 쓴다.", "### 제3조(정의)", "사원이란 다음과 같다.",
      "[설명 (제2조 · 제3조)] ㄴ", "### 제4조(차별금지)", "라.", "[설명] ㄷ"]),
    ((("규칙", "설명"), (ONE, "ㄱ"), (down(TWO), "ㄴ1"), (down(), "ㄴ2"), (down(), "ㄴ3"), (THREE, "ㄷ")),
     ["규칙 · 설명", "### 제1조(목적)", "이 규칙은 목적을 정한다.", "[설명] ㄱ", "### 제2조(범위)", "모든 사원에게 쓴다.", "[설명] ㄴ1", "[설명] ㄴ2", "[설명] ㄴ3",
      "### 제3조(정의)", "사원이란 다음과 같다.", "[설명] ㄷ"]),
    ((("규칙", "설명"), (ONE, "ㄱ"), ("", "ㄱ 이어짐"), (TWO, "ㄴ"), ("② 둘째 항", "ㄴ 이어짐"), (THREE, "ㄷ")),
     ["규칙 · 설명", "### 제1조(목적)", "이 규칙은 목적을 정한다.", "[설명] ㄱ", "[설명] ㄱ 이어짐", "### 제2조(범위)", "모든 사원에게 쓴다.", "[설명] ㄴ", "② 둘째 항",
      "[설명] ㄴ 이어짐", "### 제3조(정의)", "사원이란 다음과 같다.", "[설명] ㄷ"]),
    ((("규칙", "설명"), (ONE, down("셋에 걸침")), (TWO, down()), (THREE, down())),
     ["규칙 · 설명", "### 제1조(목적)", "이 규칙은 목적을 정한다.", "[설명] 셋에 걸침", "### 제2조(범위)", "모든 사원에게 쓴다.", "[설명] 셋에 걸침", "### 제3조(정의)",
      "사원이란 다음과 같다.", "[설명] 셋에 걸침"]),
    ((("조항", "내용"), (article(1, "목적"), "가를 정한다."), (article(2, "범위"), "제5조에 따른다."), (article(3, "정의"), "다")),
     ["조항 · 내용", "### 제1조(목적)", "[내용] 가를 정한다.", "### 제2조(범위)", "[내용] 제5조에 따른다.", "### 제3조(정의)", "[내용] 다"]),
])
def test_a_table_of_articles_is_split_by_article(rows, wanted):
    markdown, codes = read(*rows)
    assert markdown.strip().split("\n\n") == ["앞 문장이다.", *wanted, "끝 문장이다."] and codes == ()


CONTENTS = tuple(article(i, "이름", f"[필수] {i}") for i in range(1, 14))


@pytest.mark.parametrize("rows", [
    (("조항", "쪽"), *((article(i, "이름"), f"- {i} -") for i in range(1, 5))),
    (("규칙", "규칙"), (two(*CONTENTS[:7]), two(*CONTENTS[7:]))),
    (("현행", "개정안"), *((article(i, "숙박비", "10만원"), article(i, "숙박비", "12만원")) for i in (3, 4, 5))),
    (("현행", "개정안", "까닭"), (article(3, "숙박비", "10만원"), "(현행과 같음)", "-"), ("&lt;신설&gt;", article(4, "식비", "3만원"), "새로"), (article(4, "일비", "1만원"), "(삭제)", "중복"),
     (article(5, "운임", "실비"), "(현행과 같음)", "-")),
    (("현행", "개정안"), *((article(i, "숙박비", "10만원"), "12만원으로 한다") for i in (3, 4, 5))),
    (("가안", "나안"), *((article(i, "숙박비", "10만원"), article(i, "숙박비", "12만원")) for i in (3, 4, 5))),
    (("위반 조항", "처분"), (article(5, "복무"), "견책"), (article(9, "비밀"), "감봉"), (article(14, "겸직"), "정직")),
    (("구분", "근거", "한도"), *((city, "제3조(숙박비)", "12만원") for city in ("서울", "부산", "대구"))),
    (("규칙", "설명"), (ONE, "ㄱ"), (TWO, "ㄴ"))])
def test_other_tables_with_article_names_stay_tables(rows):
    markdown, codes = read(*rows)
    assert "###" not in markdown and "| --- |" in markdown and codes[0].startswith("HEADING_IN_TABLE:")


def test_a_leave_of_fifteen_days_is_found_under_its_article():
    long = " 그 밖의 사항은 따로 정한다." * 30
    rows = (("규칙", "설명"), (ONE + long, "ㄱ"), (article(2, "연차유급휴가", "15일의 유급휴가를 준다.") + long, "ㄴ" + long), (THREE + long, "ㄷ"))
    found = dict(merge_sections(read(*rows)[0], SIZES))
    assert "15일의 유급휴가" in found["제2조(연차유급휴가)"] and "[설명] ㄴ" in found["제2조(연차유급휴가)"] and "15일" not in found["제1조(목적)"]
