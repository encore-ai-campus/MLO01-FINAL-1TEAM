"""복사를 막아 둔 문서는 읽지 않음(계획 8.4): PDF 의 복사 제한 설정, 머리글 · 바닥글에 찍힌 말. 본문의 같은 말은 받음."""
from dataclasses import replace

import pytest
from convert_files import COPY_ONLY, NO_COPY, HP, docx, hp, hwpx, lines, p, pdf, text
from test_convert_scans import SCAN, WHOLE, at

from rag_pipeline.convert.errors import ConvertError, Limits
from rag_pipeline.convert.process import convert
from rag_pipeline.convert.read import run
from rag_pipeline.convert.scans import Pictures
from rag_shared.policy_settings import DEFAULTS, parse_setting

LIMITS = Limits(max_pages=20, timeout_seconds=30, copy_ban=DEFAULTS["upload_formats"].copy_ban_words)
BODY = ("제1조(목적) 이 규정은 자료를 지키는 것을 목적으로 한다.", "제2조(복사) 자료의 무단 복사 금지 원칙을 지킨다. 복제 금지 자료는 따로 둔다.")
MARK = "대외비 · 복 사  금지"


def answer(data, kind="pdf", limits=LIMITS, pictures=None):
    try:
        return run(data, kind, limits, pictures).markdown
    except ConvertError as e:
        return e.code


REFUSED = "DATA:CONVERT_COPY_FORBIDDEN"


@pytest.mark.parametrize("limits, want", [(LIMITS, REFUSED), (replace(LIMITS, copy_ban=()), REFUSED), (replace(LIMITS, copy_ban=None), BODY[0])])
def test_a_pdf_that_may_be_opened_but_not_copied(limits, want):
    """말의 목록을 비워도 PDF 의 설정은 봄. 이미 받은 원본을 다시 읽는 퇴사자 폐기(None)는 보지 않음."""
    assert want in answer(pdf(lines(*BODY), permissions=NO_COPY), limits=limits).replace("### ", "").replace("\n\n", " ")
    assert "제1조(목적)" in answer(pdf(lines(*BODY), permissions=COPY_ONLY), limits=limits) and "제1조(목적)" in answer(pdf(lines(*BODY)), limits=limits)


def test_the_mark_in_a_header_or_footer_of_word_and_hangul():
    head = f'<hp:ctrl><hp:{{0}}><hp:subList>{hp(MARK)}</hp:subList></hp:{{0}}></hp:ctrl>'
    master = {"Contents__masterpage0": f"<hp:masterPage {HP}><hp:subList>{hp(MARK)}</hp:subList></hp:masterPage>"}
    split = p('<w:r><w:t>복사</w:t></w:r><w:r><w:t> 금지</w:t></w:r>')
    files = [(docx(*BODY, header1=p(MARK)), "docx"), (docx(*BODY, header1=split), "docx"), (docx(*BODY, footer1=p("무단 복제 금지")), "docx"),
             *((hwpx(BODY[0] + "</hp:t>" + head.format(where) + "<hp:t>", BODY[1]), "hwpx") for where in ("header", "footer")), (hwpx(*BODY, **master), "hwpx")]
    assert [answer(data, kind) for data, kind in files] == [REFUSED] * len(files)
    assert all("무단 복사 금지" in answer(data, kind, replace(LIMITS, copy_ban=())) for data, kind in files)


def test_the_words_in_the_body_or_in_a_note_are_taken():
    for data, kind in ((docx(*BODY, comments=f'<w:comment w:id="1">{p(MARK)}</w:comment>', header1=p("보안 지침")), "docx"), (hwpx(*BODY), "hwpx"),
                       (pdf(lines(*BODY)), "pdf"), (pdf(lines(*BODY, top=700)), "pdf")):
        assert "무단 복사 금지" in answer(data, kind)


@pytest.mark.parametrize("page", [text(60, 805, MARK) + lines(*BODY), lines(*BODY) + text(250, 30, "본 문서는 무단 복제 금지"),
                                  text(60, 812, "문서번호 2026-17") + text(60, 800, MARK) + lines(*BODY)])
def test_one_page_of_pdf_with_the_mark_apart_from_the_body(page):
    assert answer(pdf(page)) == REFUSED


@pytest.mark.parametrize("page", [
    lines("제3조(예외) 복사 금지 자료를 옮길 때는", "부서장의 승인을 받는다.", "승인은 문서로 남긴다.", top=790),  # 본문이 머리글의 높이에서 시작함
    lines("앞의 글이다.", "뒤의 글이다.", "그 밖의 복사 금지 자료는 따로 정한다.", top=104),  # 바닥글의 높이에서 끝남
    text(60, 780, "제4조(복사 금지)") + lines("보안 문서는 옮기지 않는다.", top=700), text(60, 780, "문서 복사 금지 지침", size=16) + lines(*BODY, top=700)])
def test_the_body_may_begin_or_end_where_a_header_would_be(page):
    assert "복사 금지" in answer(pdf(page))


def test_a_header_close_to_the_body_is_found_when_it_is_repeated():
    pages = [lines(MARK, f"제{n}조(순서) {n}번째로 정한 일을 한다.", "그 일은 기한 안에 마친다.", f"끝나면 {n}번 서식을 쓴다.", top=776) for n in range(1, 5)]
    assert answer(pdf(*pages)) == REFUSED
    assert "대외비" in answer(pdf(*pages[:2])).replace("·", "")  # 두 쪽뿐이면 본문과 가를 수 없음


def test_a_scan_is_judged_by_the_letters_on_it_and_by_what_was_read():
    asked = []

    def reading(*blocks):
        return Pictures(20, lambda picture: asked.append(1) or list(blocks))
    body = at(300, "제1조(목적) 복사 금지 자료를 지킨다.")
    assert answer(pdf((text(200, 20, MARK), WHOLE, [])), pictures=reading(body)) == REFUSED and asked == []  # 글자로 찍힌 표시: 그림을 읽기 전에
    assert answer(pdf(SCAN), pictures=reading(at(30, MARK), body)) == REFUSED  # 그림에서 읽은 표시
    assert "복사 금지 자료" in answer(pdf(SCAN), pictures=reading(at(30, "문서번호 2026-17"), body, at(815, "- 1 -")))
    assert "복사 금지 자료" in answer(pdf((text(200, 20, "문서번호 2026-17"), WHOLE, [])), pictures=reading(body))


def test_the_list_reaches_the_process_that_reads():
    import asyncio
    data = docx(*BODY, header1=p("COPY  prohibited"))
    assert "제1조" in asyncio.run(convert(data, "docx", LIMITS)).markdown
    with pytest.raises(ConvertError, match="COPY_FORBIDDEN"):
        asyncio.run(convert(data, "docx", replace(LIMITS, copy_ban=("copy prohibited",))))


def test_a_stored_value_without_the_list_means_the_default():
    old = {"allowed": ["md", "pdf"], "max_pages": 10, "timeout_seconds": 60}
    assert parse_setting("upload_formats", old).copy_ban_words == ("복사 금지", "복제 금지") and parse_setting("upload_formats", old).model_dump(mode="json") == old
    for words in ([], ["반출 금지"]):
        assert parse_setting("upload_formats", old | {"copy_ban_words": words}).model_dump(mode="json") == old | {"copy_ban_words": words}
    for wrong in (None, "복사 금지", ["가"], ["복사 금지", "복사 금지"], [" 복사 금지"], [1]):
        with pytest.raises(ValueError):
            parse_setting("upload_formats", old | {"copy_ban_words": wrong})
