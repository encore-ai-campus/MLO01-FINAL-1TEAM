"""한글(HWPX) → 글: 본문 XML 에 섞인 자리 가르기, 번호 모양, Word 와 같은 글."""
import pytest
from convert_files import HP, docx, hp, hrun, htbl, hwpx, tbl, tc

from rag_pipeline.convert import blocks
from rag_pipeline.convert.errors import ConvertError, Limits
from rag_pipeline.convert.read import run as convert

LIMITS = Limits(max_pages=300, timeout_seconds=60)
SHAPES = ('<hh:numberings><hh:numbering id="1"><hh:paraHead level="1" start="1" numFormat="DIGIT">제^1조</hh:paraHead>'
          '<hh:paraHead level="2" start="1" numFormat="HANGUL_SYLLABLE">^2.</hh:paraHead></hh:numbering></hh:numberings>'
          '<hh:paraProperties><hh:paraPr id="0"><hh:heading type="NONE" idRef="0" level="0"/></hh:paraPr>'
          '<hh:paraPr id="1"><hh:heading type="NUMBER" idRef="1" level="0"/></hh:paraPr><hh:paraPr id="2"><hh:heading type="NUMBER" idRef="1" level="1"/></hh:paraPr>'
          '<hh:paraPr id="3"><hh:heading type="BULLET" idRef="1" level="0"/></hh:paraPr><hh:paraPr id="4"><hh:heading type="OUTLINE" idRef="0" level="0"/></hh:paraPr></hh:paraProperties>')


def read(*body, **parts):
    done = convert(hwpx(*body, **parts), "hwpx", LIMITS)
    return done.markdown, tuple(code.removeprefix("WARN:CONVERT_") for code in done.warnings)


def failure(*body, **parts):
    with pytest.raises(ConvertError) as e:
        convert(hwpx(*body, **parts), "hwpx", LIMITS)
    return e.value.code.removeprefix("DATA:CONVERT_")


def ctrl(inner):
    return hrun(f"<hp:ctrl>{inner}</hp:ctrl>")


def sub(text):
    return f"<hp:subList>{hp(text)}</hp:subList>"


def test_text_after_marks_inside_a_run_is_kept():
    text, codes = read(hp("한도<hp:tab/>1박<hp:lineBreak/>10<hp:nbSpace/>만원<hp:fwSpace/>이하 <hp:markpenBegin/>강조<hp:markpenEnd/> 뒤 010<hp:hyphen/>1234"))
    assert text == "한도 1박\n10 만원 이하 강조 뒤 010-1234\n" and codes == ()


def test_parts_mixed_into_the_body_are_told_apart():
    text, codes = read(
        hp(hrun("본문") + ctrl(f"<hp:header>{sub('머리글')}</hp:header>") + ctrl(f"<hp:footNote>{sub('각주 글')}</hp:footNote>") + hrun("이다.")),
        hp(ctrl(f"<hp:hiddenComment>{sub('숨은 설명')}</hp:hiddenComment>") + ctrl('<hp:fieldBegin type="MEMO">' + sub("메모") + "</hp:fieldBegin>") + hrun("둘째")),
        hp(ctrl('<hp:fieldBegin type="CLICK_HERE"><hp:parameters><hp:stringParam>이름을 쓰세요</hp:stringParam></hp:parameters></hp:fieldBegin>') + ctrl("<hp:fieldEnd/>") + hrun("셋째")))
    assert text == "본문[각주 1]이다.\n\n[각주 1] 각주 글\n\n둘째\n\n셋째\n"
    assert codes == ("COMMENT:2", "HEADER_FOOTER:1", "PLACEHOLDER:1")
    done = convert(hwpx(hp(hrun("본문") + ctrl(f"<hp:header>{sub('극비')}</hp:header>"))), "hwpx", LIMITS)
    assert (done.left_out, done.is_unread) == ("극비", False)


def test_shapes_formulas_and_pictures():
    text, codes = read(
        hp(hrun(f"<hp:rect><hp:drawText>{sub('글상자')}</hp:drawText></hp:rect>") + hrun("앞")),
        hp(hrun("<hp:equation><hp:script>기본급 over 209</hp:script></hp:equation>")),
        hp(hrun("<hp:dutmal><hp:mainText>限度</hp:mainText><hp:subText>한도</hp:subText></hp:dutmal>")),
        hp(hrun('<hp:compose composeText="겹"/>') + hrun('<hp:textart text="글맵시"/>')),
        hp(hrun(f"<hp:pic><hp:caption>{sub('조직도')}</hp:caption><hp:shapeComment>원본 그림의 이름: 비밀.png</hp:shapeComment></hp:pic>")))
    assert text == "앞\n\n글상자\n\n기본급 over 209\n\n限度(한도)\n\n겹글맵시\n\n[그림]\n\n조직도\n"
    assert codes == ("FORMULA:1", "IMAGE:1", "OVERLAP:1", "RUBY:1", "WORD_ART:1")


def test_paragraph_numbers_outlines_and_bullets():
    text, _ = read(hp("(목적) 가", "1"), hp("서울", "2"), hp("부산", "2"), hp("(정의) 나", "1"), hp("대구", "2"), hp("점", "3"),
                   hp(hrun('<hp:secPr outlineShapeIDRef="1"/>') + hrun("(개요) 다"), "4"), header=SHAPES)
    assert text.split("\n\n") == ["### 제1조(목적)", "가", "가. 서울", "나. 부산", "### 제2조(정의)", "나", "가. 대구", "- 점", "### 제3조(개요)", "다\n"]


def test_numbers_start_from_the_given_value_and_paths_are_told():
    shapes = SHAPES.replace('level="1" start="1"', 'level="1" start="7"').replace("^2.", "^N")
    text, codes = read(hp("(목적) 가", "1"), hp("서울", "2"), header=shapes)
    assert text.split("\n\n") == ["### 제7조(목적)", "가", "7.가. 서울\n"] and codes == ("NUMBER_SHAPE:1",)


def test_tables_with_captions_merges_and_nesting():
    inner = htbl((0, 0, 1, 1, "12만"), (0, 1, 1, 1, "평일"))
    table = htbl((0, 0, 1, 1, "구분"), (0, 1, 1, 2, "한도"), (1, 0, 2, 1, "숙박"), (1, 1, 1, 1, "서울"), (1, 2, 1, 1, hp(hrun(inner))), (2, 1, 1, 1, "그 밖"), (2, 2, 1, 1, "9만"))
    text, _ = read(hp(hrun(table.replace("<hp:tbl>", f"<hp:tbl><hp:caption>{sub('여비 지급표')}</hp:caption>", 1))))
    assert text.splitlines() == ["여비 지급표", "", "| 구분 | 한도 |  |", "| --- | --- | --- |", "| 숙박 | 서울 | 12만 평일 |", "| 숙박 | 그 밖 | 9만 |"]


def test_the_same_rules_in_word_and_hangul_give_the_same_text():
    rows = (("구분", "한도"), ("서울", "12만원"))
    lines = ("제1장 총칙", "제1조(목적) 이 규정은 여비를 정한다.", "제2조(한도)", "한도는 표와 같다.")
    word = convert(docx(*lines, tbl(*(tuple(tc(cell) for cell in row) for row in rows))), "docx", LIMITS)
    hangul = convert(hwpx(*lines, hp(hrun(htbl(*((r, c, 1, 1, cell) for r, row in enumerate(rows) for c, cell in enumerate(row)))))), "hwpx", LIMITS)
    assert word == hangul


@pytest.mark.parametrize("line", ["제1장. 총칙", "제1장: 총칙", "제1조. 목적"])
def test_titles_written_with_a_dot_are_kept_whole(line):
    assert read(line, "제2조(정의) 여비란")[0].startswith(f"{'##' if '장' in line else '###'} {line}\n\n### 제2조(정의)")


def test_open_changes_are_refused():
    assert failure(hp('<hp:t><hp:insertBegin Id="1"/>12만원<hp:insertEnd Id="1"/></hp:t>'.join(("<hp:run>", "</hp:run>")))) == "TRACKED_CHANGES"


def test_sections_are_read_in_number_order_and_unknown_parts_fail():
    more = {f"Contents__section{n}": f"<hs:sec {HP}>{hp(f'{n}번 구역')}</hs:sec>" for n in (10, 2)}
    assert read("처음", **more)[0] == "처음\n\n2번 구역\n\n10번 구역\n"
    assert failure("처음", Contents__other=f"<hs:sec {HP}>{hp('모르는 자리')}</hs:sec>") == "TEXT_LOST"
    assert read("처음", Contents__masterpage0=f"<hs:sec {HP}>{hp('바탕쪽')}</hs:sec>")[1] == ("HEADER_FOOTER:1",)


@pytest.mark.parametrize("body", [hp("한도<hp:tab/>12만원"), hp(hrun('<hp:textart text="12만원"/>'))])
def test_a_reader_that_drops_text_fails(monkeypatch, body):
    """변형: 글 사이의 표시 뒤를 버리는, 널리 쓰는 읽기의 결함."""
    monkeypatch.setattr(blocks, "plain", lambda text: text.replace("12만원", ""))
    assert failure("앞", body) == "TEXT_LOST"


def test_a_merge_count_larger_than_the_table_is_harmless():
    assert failure(hp(hrun(htbl((0, 0, 1, 999999, "가"), (1, 0, 1, 1, "나"))))) == "TOO_LARGE"
    assert read(hp(hrun(htbl((0, 0, 999999, 1, "가"), (0, 1, 1, 1, "나")))))[0].startswith("| 가 | 나 |")
