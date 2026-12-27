"""Word → 글: 자리마다의 처리, 자동 번호, 빠짐 검사."""
import pytest
from convert_files import docx, p, run, tbl, tc, word_part

from rag_pipeline.convert import blocks
from rag_pipeline.convert import docx as reader
from rag_pipeline.convert.errors import ConvertError, Limits
from rag_pipeline.convert.read import run as convert

LIMITS = Limits(max_pages=300, timeout_seconds=60)
NUMBERING = ('<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="제%1조"/><w:suff w:val="nothing"/></w:lvl>'
             '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="ganada"/><w:lvlText w:val="%2."/></w:lvl></w:abstractNum>'
             '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
             '<w:num w:numId="2"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride></w:num>')
STYLES = ('<w:style w:type="paragraph" w:styleId="Base"><w:name w:val="조문"/><w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr></w:style>'
          '<w:style w:type="paragraph" w:styleId="Clause"><w:name w:val="조문2"/><w:basedOn w:val="Base"/></w:style>'
          '<w:style w:type="paragraph" w:styleId="TOC1"><w:name w:val="toc 1"/></w:style>'
          '<w:style w:type="character" w:styleId="Secret"><w:name w:val="숨김"/><w:rPr><w:vanish/></w:rPr></w:style>')


def numbered(text, number=1, level=0):
    return p(run(text), f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{number}"/></w:numPr>')


def read(*body, **parts):
    done = convert(docx(*body, **parts), "docx", LIMITS)
    return done.markdown, tuple(code.removeprefix("WARN:CONVERT_") for code in done.warnings)


def failure(*body, **parts):
    with pytest.raises(ConvertError) as e:
        convert(docx(*body, **parts), "docx", LIMITS)
    return e.value.code.removeprefix("DATA:CONVERT_")


def test_automatic_numbers_become_text():
    text, _ = read(numbered("(목적) 이 규정은"), numbered("서울", level=1), numbered("부산", level=1), numbered("(정의) 여비란"), numbered("대구", level=1),
                   numbered("(시행일) 다시 1조", number=2), numbering=NUMBERING)
    assert text.split("\n\n") == ["### 제1조(목적)", "이 규정은", "가. 서울", "나. 부산", "### 제2조(정의)", "여비란", "가. 대구", "### 제1조(시행일)", "다시 1조\n"]


def levels(*shapes, overrides=""):
    """shapes: (시작, 글자 꼴, 더 적을 것). 번호 1 은 그대로, 2 는 `overrides` 를 붙인 것."""
    each = "".join(f'<w:lvl w:ilvl="{i}"><w:start w:val="{start}"/><w:numFmt w:val="decimal"/><w:lvlText w:val="{label}"/>{more}</w:lvl>' for i, (start, label, more) in enumerate(shapes))
    return (f'<w:abstractNum w:abstractNumId="0">{each}</w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
            f'<w:num w:numId="2"><w:abstractNumId w:val="0"/>{overrides}</w:num>')


def restart_at(level, start):
    return f'<w:lvlOverride w:ilvl="{level}"><w:startOverride w:val="{start}"/></w:lvlOverride>'


def test_a_generated_article_number_needs_no_bracket():
    long = "회사는 이 계약에 따라 투자자에게 다음과 같이 보장한다."
    text, codes = read(numbered("목적"), "이 계약은", numbered(long), numbered("제1조의 금액은 다음과 같다."), "제4조 회사는 손으로 쓴 번호다.", numbering=NUMBERING.replace("%1조", "%1조 "))
    assert text.split("\n\n")[:4] == ["### 제1조(목적)", "이 계약은", "### 제2조", long]
    assert "### 제3조\n\n제1조의 금액은" in text and codes == ("UNUSED_HEADING:1",)


def test_article_numbers_go_on_across_chapters():
    chapters = levels((1, "제%1장", ""), (1, "제%2조", '<w:lvlRestart w:val="0"/>'))
    text, _ = read(numbered("총칙"), numbered("(목적) 가", level=1), numbered("(정의) 나", level=1), numbered("여비"), numbered("(한도) 다", level=1), numbering=chapters)
    assert [line for line in text.splitlines() if line.startswith("#")] == ["## 제1장 총칙", "### 제1조(목적)", "### 제2조(정의)", "## 제2장 여비", "### 제3조(한도)"]


def test_a_level_restarts_only_after_the_level_it_names():
    third = levels((1, "%1.", ""), (1, "%2)", ""), (1, "(%3)", '<w:lvlRestart w:val="1"/>'))
    text, _ = read(*(numbered("가", level=n) for n in (0, 1, 2, 1, 2, 0, 1, 2)), numbering=third)
    assert text.split() == "1. 가 1) 가 (1) 가 2) 가 (2) 가 2. 가 1) 가 (1) 가".split()


def test_a_number_starts_again_from_the_given_value():
    text, _ = read(numbered("가"), numbered("나"), numbered("다", number=2), numbered("라", number=2), numbering=levels((1, "%1.", ""), overrides=restart_at(0, 5)))
    assert text.split() == "1. 가 2. 나 5. 다 6. 라".split()


def test_a_restart_first_used_at_a_lower_level_has_no_zero():
    both = levels((1, "%1.", ""), (1, "%1.%2", ""), overrides=restart_at(0, 1) + restart_at(1, 1))
    text, _ = read(numbered("가"), numbered("나", number=2, level=1), numbered("다", number=2, level=1), numbering=both)
    assert text.split() == "1. 가 1.1 나 1.2 다".split()


def test_numbers_come_from_the_style_and_can_be_turned_off():
    styled = p(run("(목적) 가"), '<w:pStyle w:val="Clause"/>')
    off = p(run("번호 끔"), '<w:pStyle w:val="Clause"/><w:numPr><w:numId w:val="0"/></w:numPr>')
    assert read(styled, off, styled, numbering=NUMBERING, styles=STYLES)[0].count("### 제2조(목적)") == 1


@pytest.mark.parametrize("line", ["제1장. 총칙", "제1장: 총칙", "제1조. 목적"])
def test_titles_written_with_a_dot_are_kept_whole(line):
    text, _ = read(line, "제2조(정의) 여비란")
    assert text.startswith(f"{'##' if '장' in line else '###'} {line}\n\n### 제2조(정의)")


def test_footnotes_follow_their_paragraph():
    text, codes = read(p(run("한도는 5만원") + '<w:r><w:footnoteReference w:id="2"/></w:r>' + run("이다.")), "다음 문단",
                       footnotes=f'<w:footnote w:id="0"><w:p/></w:footnote><w:footnote w:id="2">{p("부가세 별도")}</w:footnote>')
    assert text == "한도는 5만원[각주 1]이다.\n\n[각주 1] 부가세 별도\n\n다음 문단\n" and codes == ()


def test_text_box_is_written_once_though_stored_twice():
    box = f"<w:txbxContent>{p('글상자 글')}</w:txbxContent>"
    text, codes = read(p(f"<w:r><mc:AlternateContent><mc:Choice>{box}</mc:Choice><mc:Fallback><w:pict>{box}</w:pict></mc:Fallback></mc:AlternateContent></w:r>" + run("앞 글")))
    assert text == "앞 글\n\n글상자 글\n" and codes == ()


def test_nested_and_merged_tables():
    text, _ = read(tbl(("구분", tc("한도", '<w:gridSpan w:val="2"/>')),
                       (tc("숙박", '<w:vMerge w:val="restart"/>'), "서울", tc(tbl(("12만", "평일")) + "<w:p/>")),
                       (tc("<w:p/>", "<w:vMerge/>"), "그 밖", "9만")))
    assert text.splitlines() == ["| 구분 | 한도 |  |", "| --- | --- | --- |", "| 숙박 | 서울 | 12만 평일 |", "| 숙박 | 그 밖 | 9만 |"]


def test_controls_links_fields_and_formulas_keep_their_text():
    text, codes = read(
        f"<w:sdt><w:sdtContent>{p('제3조(양식) 칸 안의 글')}</w:sdtContent></w:sdt>",
        p('<w:r><w:instrText> REF a </w:instrText></w:r>' + run("앞의 제5조") + f'<w:fldSimple w:instr="DATE">{run(" 참조")}</w:fldSimple>'
          + f"<w:hyperlink>{run(' 링크')}</w:hyperlink><w:smartTag>{run(' 태그')}</w:smartTag>"),
        p("<m:oMath><m:f><m:num><m:r><m:t>기본급</m:t></m:r></m:num><m:den><m:r><m:t>209</m:t></m:r></m:den></m:f></m:oMath>"),
        p(run("010") + "<w:r><w:noBreakHyphen/></w:r>" + run("1234")),
        p('<w:r><w:ruby><w:rt>' + run("한도") + "</w:rt><w:rubyBase>" + run("限度") + "</w:rubyBase></w:ruby></w:r>"),
        p('<w:r><w:pict><v:shape><v:textpath string="대외비"/></v:shape></w:pict></w:r>'),
        p('<w:r><w:sym w:font="Wingdings" w:char="F0FE"/><w:sym w:font="X" w:char="F0FE"/><w:sym w:font="Wingdings" w:char="F123"/></w:r>' + run("동의")),
        p(run("5") + "".join(f'<w:r><w:sym w:font="{font}" w:char="{code}"/></w:r>' for font, code in (("Symbol", "F0A3"), ("Symbol", "00b3"), ("Symbol", "F0B1"), ("Symbol", "F0B4"), ("Wingdings 2", "F0A3"), ("Symbol", "F06C")))),
        p('<w:r><w:fldChar><w:ffData><w:ddList><w:result w:val="1"/><w:listEntry w:val="상"/><w:listEntry w:val="하"/></w:ddList></w:ffData></w:fldChar></w:r>'))
    for wanted in ("### 제3조(양식)", "칸 안의 글", "제5조 참조 링크 태그", "(기본급)/(209)", "010-1234", "限度(한도)", "대외비", "☑[기호][기호]동의", "5≤≥±×□[기호]", "\n하\n"):
        assert wanted in text
    assert codes == ("FORMULA:1", "RUBY:1", "SYMBOL:9", "WORD_ART:1")


def test_what_is_left_out_can_be_searched():
    """이관이 비밀 표시를 찾는 자리. 낱말이 조각으로 나뉘어도 이어짐."""
    done = convert(docx("본문", header1=p(run("극") + run("비")), footer2=p('<w:r><w:pict><v:shape><v:textpath string="대외비"/></v:shape></w:pict></w:r>'),
                        comments=p(run("메모 글"))), "docx", LIMITS)
    assert set(done.left_out.split("\n")) == {"극비", "대외비", "메모 글"} and not done.is_unread and done.markdown == "본문\n"
    picture = p("<w:r><w:drawing><pic:pic/></w:drawing></w:r>")
    assert convert(docx("본문", header1=picture), "docx", LIMITS).is_unread and not convert(docx("본문", picture), "docx", LIMITS).is_unread


def test_what_is_left_out_is_counted_by_kind():
    text, codes = read(
        "본문", p(run("숨긴 글", "<w:rPr><w:vanish/></w:rPr>") + run("모양으로 숨김", '<w:rPr><w:rStyle w:val="Secret"/></w:rPr>') + run("보임", '<w:rPr><w:vanish w:val="0"/></w:rPr>')),
        p("<w:r><w:drawing><pic:pic/></w:drawing></w:r>"), p("<w:r><w:drawing><c:chart/></w:drawing></w:r>"), p("<w:r><w:drawing><dgm:relIds/></w:drawing></w:r>"),
        p('<w:r><w:object><v:shape><v:imagedata/></v:shape><o:OLEObject/></w:object></w:r>'), "<w:altChunk/>",
        f"<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>{p('여기를 누르세요')}</w:sdtContent></w:sdt>",
        styles=STYLES, header1=p("사규집"), comments=f'<w:comment w:author="홍길동">{p("메모 글")}</w:comment>',
        **{"charts/chart1": f"<w:x>{p('차트 글')}</w:x>"})
    assert text == "본문\n\n보임\n\n" + "\n\n".join(["[그림]"] * 5) + "\n"
    assert codes == ("CHART:1", "COMMENT:1", "EMBEDDED:2", "HEADER_FOOTER:1", "HIDDEN:2", "IMAGE:1", "PLACEHOLDER:1", "SMARTART:1")


def test_table_of_contents_style_is_left_out():
    text, codes = read(p(run("제1조(목적)") + "<w:r><w:tab/></w:r>" + run("3"), '<w:pStyle w:val="TOC1"/>'), "제1조(목적) 이 규정은", styles=STYLES)
    assert text == "### 제1조(목적)\n\n이 규정은\n" and codes == ("TOC:1",)


@pytest.mark.parametrize("mark", ["<w:ins>{}</w:ins>", "<w:del><w:r><w:delText>10만원</w:delText></w:r></w:del>", "<w:moveFrom>{}</w:moveFrom>", "<w:moveTo>{}</w:moveTo>"])
def test_open_changes_are_refused_even_in_notes(mark):
    changed = p(mark.format(run("12만원")))
    assert failure(changed) == "TRACKED_CHANGES"
    assert failure("본문", footnotes=f'<w:footnote w:id="2">{changed}</w:footnote>') == "TRACKED_CHANGES"


def test_format_only_changes_are_accepted():
    text, _ = read(p(run("12만원", "<w:rPr><w:b/><w:rPrChange><w:rPr/></w:rPrChange></w:rPr>"), "<w:pPrChange><w:pPr/></w:pPrChange>"))
    assert text == "12만원\n"


@pytest.mark.parametrize("rule, body", [
    ("_word_art", p('<w:r><w:pict><v:textpath string="대외비"/></w:pict></w:r>')),
    ("_text", p("12만원")),
    ("_note", p(run("한도") + '<w:r><w:footnoteReference w:id="2"/></w:r>')),
])
def test_a_reader_that_forgets_a_place_fails(monkeypatch, rule, body):
    """변형: 어떤 자리를 지나치거나, 썼다고 하고 글을 버린 변환기."""
    notes = {"footnotes": f'<w:footnote w:id="2">{p("각주")}</w:footnote>'}
    if rule != "_note":
        monkeypatch.setattr(reader._Docx, rule, lambda self, el, out: None)
        assert failure("앞", body, **notes) == "TEXT_LOST"
    monkeypatch.undo()
    monkeypatch.setattr(blocks, "plain", lambda text: text.replace("12만원", "").replace("대외비", "").replace("각주", ""))
    assert failure("앞", body, **notes) == "TEXT_LOST"


def test_text_in_an_unknown_part_is_lost_text():
    assert failure("본문", **{"newThing": p("모르는 자리의 글")}) == "TEXT_LOST"


def test_word_written_in_strict_form_reads_the_same():
    data = {"word/document.xml": word_part("document", f"<w:body>{p('제1조(목적) 가')}</w:body>").replace(
        "http://schemas.openxmlformats.org/wordprocessingml/2006/main", "http://purl.oclc.org/ooxml/wordprocessingml/main")}
    from convert_files import packed
    assert convert(packed(data), "docx", LIMITS).markdown == "### 제1조(목적)\n\n가\n"


def test_a_file_without_text_is_empty():
    assert failure("<w:p/>") == "EMPTY"


def test_a_new_kind_of_chart_and_a_linked_document_are_reported():
    chart = "<w:r><mc:AlternateContent><mc:Choice><w:drawing><cx:chart/></w:drawing></mc:Choice><mc:Fallback><w:drawing><a:t>이 버전에서는 볼 수 없습니다</a:t></w:drawing></mc:Fallback></mc:AlternateContent></w:r>"
    assert read(p(run("앞") + chart), p(run("뒤") + "<w:subDoc/>")) == ("앞[그림]\n\n뒤[그림]\n", ("CHART:1", "EMBEDDED:1"))


def test_characters_only_one_font_knows_are_counted():
    assert read("가\ue0bc\uf8f7 나", tbl(("\U000f0001", "다"))) == ("가\ue0bc\uf8f7 나\n\n| \U000f0001 | 다 |\n| --- | --- |\n", ("UNREADABLE:3",))
