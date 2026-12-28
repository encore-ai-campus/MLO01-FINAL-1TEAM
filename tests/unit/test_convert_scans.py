"""스캔한 쪽: 어느 쪽을 그림으로 읽는지, 읽은 글이 문서가 되는 규칙, 검수자에게 알리는 것, 프로세스 사이의 주고받기."""
import asyncio
import dataclasses
import io
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from convert_files import docx, lines, pdf, text
from PIL import Image

from rag_pipeline.convert import process, scans
from rag_pipeline.convert.errors import NOTICE, ConvertError, Limits, is_from_picture
from rag_pipeline.convert.messages import dump_blocks, load_blocks
from rag_pipeline.convert.read import run
from rag_pipeline.convert.scans import Pictures
from rag_shared.policy_settings.scan import DEFAULT_SCAN
from rag_shared.text_reading import Cell, ReadFailed, Table, Text, wire

LIMITS = Limits(max_pages=20, timeout_seconds=30)
WHOLE = (595, 842)
SCAN = ("", WHOLE, [])
FIXTURES = Path(__file__).parents[1] / "fixtures/text_reading"


def at(top, words, left=60, right=500, form="line"):
    """그림에서 위에서 `top` 포인트에 있는 줄."""
    k = scans.DPI / 72
    return Text(words, form, (left * k, top * k, right * k, (top + 12) * k))


def read(data, *answers, max_pages=20):
    """쪽마다 차례로 답함. (변환 결과, 받은 그림)"""
    seen, left = [], list(answers)

    def reader(picture):
        seen.append(picture)
        return left.pop(0)
    return run(data, "pdf", LIMITS, Pictures(max_pages, reader)), seen


def warned(done) -> set[str]:
    assert all(NOTICE.fullmatch(code) for code in done.warnings)
    return {code.removeprefix("WARN:CONVERT_") for code in done.warnings}


# --- 어느 쪽을 읽는지 ---
def test_only_pages_without_letters_are_read_and_all_stay_in_order():
    done, seen = read(pdf(lines("제1조(목적) 이 규정은 여비를 정하는 것을 목적으로 한다."), SCAN, lines("제3조(시행) 이 규정은 공포한 날부터 시행하는 것으로 한다.")), [at(100, "제2조(범위) 모든 직원에게 적용한다.")])
    assert len(seen) == 1 and [line for line in done.markdown.splitlines() if line.startswith("#")] == ["### 제1조(목적)", "### 제2조(범위)", "### 제3조(시행)"]
    assert warned(done) == {"SCANNED_PAGE:1:p2"} and is_from_picture(done.warnings) and not done.is_unread


def test_a_page_with_only_a_mark_in_the_margin_is_a_scan_too():
    mark = text(200, 20, "대외비 문서번호 2026-17 본 문서를 복사하지 말 것")
    done, seen = read(pdf((mark, WHOLE, [])), [at(100, "본문이다."), at(810, "대외비 문서번호 2026-17")])
    assert len(seen) == 1 and "본문이다." in done.markdown and done.markdown.count("대외비") == 1 and warned(done) == {"SCANNED_PAGE:1:p1"}


def test_a_layer_of_letters_is_kept_but_never_published_unseen():
    done, seen = read(pdf((lines("제1조(목적) 이 규정은 여비를 정하는 것을 목적으로 한다.", top=500), WHOLE, [])))
    assert seen == [] and warned(done) == {"OCR_LAYER:1:p1"} and is_from_picture(done.warnings)
    assert not is_from_picture(["WARN:CONVERT_IMAGE:1", "WARN:SALARY_LEFT:1", "WARN:CONVERT_UNREAD_PAGE:1:p1"])


def test_a_page_with_nothing_to_read_is_told_as_before():
    done, _ = read(pdf(lines("제1조(목적) 이 규정은 여비를 정하는 것을 목적으로 한다."), SCAN), [])
    assert warned(done) == {"UNREAD_PAGE:1:p2"} and done.is_unread and not is_from_picture(done.warnings)
    for answer in ([], [Text(" \u200b\x00 ")], [Table((Cell(0, 0, 1, 1, " "),))]):
        with pytest.raises(ConvertError, match="SCANNED"):
            read(pdf(SCAN), answer)


def test_too_many_scanned_pages_stop_before_the_first_is_read():
    data = pdf(SCAN, lines("글자가 있는 쪽은 세지 않으므로 끝에 들지 않는다."), SCAN)
    assert len(read(data, [at(100, "가")], [at(100, "나")], max_pages=2)[1]) == 2
    seen = []
    with pytest.raises(ConvertError, match="SCAN_TOO_MANY_PAGES"):
        run(data, "pdf", LIMITS, Pictures(1, seen.append))
    assert seen == []


# --- 그림 ---
@pytest.mark.parametrize("box, more, size", [((595, 842), "", (2479, 3508)), ((842, 595), "/Rotate 90", (2479, 3508)), ((3000, 4000), "", None)])
def test_the_picture_is_the_page_as_people_see_it(box, more, size):
    data = pdf(("", box, [], more)).replace(b"/MediaBox [0 0 595 842]", b"/MediaBox [0 0 %d %d]" % box)
    [picture] = read(data, [Text("가")])[1]
    image = Image.open(io.BytesIO(picture))
    assert image.format == "JPEG"
    if size:
        assert max(abs(a - b) for a, b in zip(image.size, size)) <= 1
    else:  # 큰 종이는 줄여서
        assert 0.99 * scans.PIXELS_MAX < image.width * image.height <= scans.PIXELS_MAX * 1.001


# --- 읽은 글 → 문서 ---
def saved(name):
    return wire.blocks(wire.APIS[name.split("_")[0]], (FIXTURES / f"{name}.json").read_bytes())


@pytest.mark.parametrize("name, guessed", [("ocr_table", True), ("layout_table", False)])
def test_a_real_answer_becomes_clauses_and_a_table(name, guessed):
    found = saved(name)  # 300dpi 그림의 답
    done, _ = read(pdf(SCAN), found)
    text_ = "".join(done.markdown.split())
    assert "|계약|용역계약체결|600만원이하|1,800만원이하|1,800만원초과||계약|공사도급계약|800만원이하|" in text_
    assert "###제34조(목적)" in text_ and "##별표1위임" in text_
    assert "긴급한경우에는543,000원까지늘릴수있다." in text_  # 줄을 넘은 문장
    assert ("MAYBE_TABLE:2:p1" in warned(done)) is guessed and "SCANNED_PAGE:1:p1" in warned(done)


def test_pieces_far_apart_are_not_joined_with_their_neighbours():
    row = at(112, "팀장 | 300만원 이하", form="row")
    done, _ = read(pdf(SCAN), [at(100, "오른쪽 끝까지 찬 줄이어서 다음 줄과 이어질 줄"), row, at(124, "본부장 | 3,000만원 이하", form="row"), at(136, "끝까지 찬 다른 줄")])
    assert [line for line in done.markdown.splitlines() if line] == ["오른쪽 끝까지 찬 줄이어서 다음 줄과 이어질 줄", "팀장 | 300만원 이하", "본부장 | 3,000만원 이하", "끝까지 찬 다른 줄"]
    assert "MAYBE_TABLE:2:p1" in warned(done)


def test_paragraphs_stay_paragraphs():
    done, _ = read(pdf(SCAN), [at(100, "문단 하나가 오른쪽 끝까지 참", form="paragraph"), at(112, "다른 문단", form="paragraph")])
    assert done.markdown == "문단 하나가 오른쪽 끝까지 참\n\n다른 문단\n"


def test_words_do_not_stick_together_next_to_pages_with_letters():
    """글자가 있는 쪽은 줄 끝의 빈칸으로 낱말을 가르지만, 그림에서 읽은 줄에는 그 표시가 없음."""
    letters = lines("출장비는 실비로 정산하고 영수증을 붙이는 것이 원칙이며 기한은 귀임한 날부터 십사 일이다 ", "그 밖의 것은 재무팀이 정한다.")
    done, _ = read(pdf(letters, SCAN), [at(100, "신청인은 영수증을 갖추어 정산"), at(112, "해야 하며 기한을 지킨다.")])
    assert "정산 해야 하며" in done.markdown


def test_running_heads_are_dropped_and_do_not_count_as_tables():
    pages = [[at(30, "여비 규정 | GA-1", form="row"), at(100 + n, f"본문 {n}번 문장이다."), at(810, f"- {n} -")] for n in range(1, 5)]
    done, _ = read(pdf(*[SCAN] * 4), *pages)
    assert "GA-1" not in done.markdown and "본문 3번" in done.markdown and warned(done) == {"MARGIN_LINE:8", "SCANNED_PAGE:4:p1-4"}


def test_a_scanned_table_is_not_joined_with_the_next_page():
    table = Table((Cell(0, 0, 1, 1, "가"), Cell(0, 1, 1, 1, "나"), Cell(1, 0, 1, 1, "1"), Cell(1, 1, 1, 1, "2")))
    done, _ = read(pdf(SCAN, SCAN), [table], [table])
    assert done.markdown.count("| 가 | 나 |") == 2 and warned(done) == {"SCANNED_PAGE:2:p1-2"}


def test_letters_the_database_cannot_hold_are_dropped():
    done, _ = read(pdf(SCAN), [at(100, "가\x00나\ud800다"), Table((Cell(0, 0, 1, 1, "라\ud800"), Cell(0, 1, 1, 1, "마")))])
    assert "가나다" in done.markdown and "| 라 | 마 |" in done.markdown
    done.markdown.encode()


# --- 검수자에게 ---
def test_values_from_a_chart_and_a_red_stamp_are_told_with_their_pages():
    red = ("1 0 0 rg 100 750 40 40 re f\n", (595, 700), [])
    done, _ = read(pdf(SCAN, red), [Table((Cell(0, 0, 1, 1, "분기"), Cell(0, 1, 1, 1, "매출")), chart=True)], [at(100, "본문이다.")])
    assert warned(done) == {"SCANNED_PAGE:2:p1-2", "CHART_READ:1:p1", "STAMP:1:p2"}
    assert done.is_unread  # `대외비` 도장일 수 있어 이관이 보류함


@pytest.mark.parametrize("words, kinds", [
    ("9OO1O1-1234567", {"PII_RESIDENT_REGISTRATION_NUMBER"}), ("900101-l234567", {"PII_RESIDENT_REGISTRATION_NUMBER"}), ("O10-1234-567B", {"PII_PHONE_NUMBER"}),
    ("900101-1234567", set()), ("금액 5,OOO원 BOSS SOLO 제1O조", set())])
def test_a_misread_number_that_cannot_be_hidden_is_told(words, kinds):
    """바르게 읽은 번호는 뒤에서 가려지므로 여기서 말하지 않음."""
    done, _ = read(pdf(SCAN, SCAN), [at(100, "첫 쪽")], [at(100, f"담당 {words} 님")])
    assert warned(done) == {"SCANNED_PAGE:2:p1-2", *(f"{kind}:1:p2" for kind in kinds)}


# --- 프로세스 사이 ---
class Reader:
    timeout_s = 1.0

    def __init__(self, answer=(at(300, "본문이다."),), wait=0.0, error=None):
        self.answer, self.wait, self.error, self.seen, self.held = answer, wait, error, 0, 0

    @asynccontextmanager
    async def slot(self):
        self.held += 1
        try:
            yield
        finally:
            self.held -= 1

    async def read(self, image):
        assert self.held == 1
        self.seen += 1
        await asyncio.sleep(self.wait)
        if self.error:
            raise ReadFailed(self.error)
        return list(self.answer)


def converted(data, reader, kind="pdf", limits=LIMITS, **policy):
    reading = process.Reading.of(reader, DEFAULT_SCAN.model_copy(update=policy))
    return asyncio.run(process.convert(data, kind, limits, reading))


@pytest.mark.parametrize("pages, asked", [((SCAN, SCAN), 1), ((lines("제1조(목적) 여비를 정한다."),), 0)])
def test_what_to_ask_first_is_asked_once_before_the_first_picture(pages, asked):
    reader, seen = Reader(), []

    async def ask():
        seen.append(reader.seen)
    reading = dataclasses.replace(process.Reading.of(reader, DEFAULT_SCAN), ask_first=ask)
    asyncio.run(process.convert(pdf(*pages), "pdf", LIMITS, reading))
    assert seen == [0] * asked


def test_the_worker_reads_the_pictures_of_the_child():
    answer = [at(100, "제1조(목적) 여비를 정한다."), Table((Cell(0, 0, 1, 1, "가"), Cell(0, 1, 1, 1, "나")), guessed=True)]
    reader = Reader(answer)
    done = converted(pdf(SCAN, SCAN), reader)
    assert reader.seen == 2 and reader.held == 0 and done.markdown.count("### 제1조(목적)") == 2 and "| 가 | 나 |" in done.markdown
    assert load_blocks(dump_blocks(answer)) == answer and load_blocks(dump_blocks(answer))[0].box == pytest.approx(answer[0].box)
    assert converted(docx("글이다."), reader, "docx").markdown == "글이다.\n" and reader.seen == 2


@pytest.mark.parametrize("reader, policy", [(None, {}), (Reader(), {"enabled": False})], ids=["주소 없음", "회사가 끔"])
def test_without_a_reader_a_scan_fails_as_before(reader, policy):
    with pytest.raises(ConvertError, match="CONVERT_SCANNED"):
        converted(pdf(SCAN), reader, **policy)
    assert reader is None or reader.seen == 0


def test_waiting_for_the_reader_is_not_converting():
    """읽는 시간은 바꾸는 시간의 끝에 들지 않고, 따로 끝이 있음."""
    limits = Limits(max_pages=20, timeout_seconds=2)
    assert "본문" in converted(pdf(SCAN, SCAN, SCAN), Reader(wait=0.8), limits=limits).markdown
    slow, started = Reader(wait=0.8), time.monotonic()
    with pytest.raises(ConvertError, match="SCAN_TIMEOUT"):
        converted(pdf(SCAN, SCAN, SCAN), slow, timeout_seconds=1)
    assert slow.seen == 2 and slow.held == 0 and time.monotonic() - started < 5  # 합으로 셈


def test_a_silent_server_is_tried_again_even_where_the_scan_time_is_shorter():
    """한 장을 읽는 중에는 끊지 않음: 서버의 답 상한이 먼저 말해야 다시 할 일이 됨."""
    class Silent(Reader):
        async def read(self, image):
            await asyncio.sleep(1.2)
            raise ReadFailed("TIMEOUT")
    with pytest.raises(ReadFailed, match="TIMEOUT"):
        converted(pdf(SCAN), Silent(), timeout_seconds=1)


def test_a_reader_that_fails_is_not_a_broken_document():
    reader = Reader(error="UNREACHABLE")
    with pytest.raises(ReadFailed, match="UNREACHABLE"):
        converted(pdf(SCAN, SCAN), reader)
    assert reader.seen == 1 and reader.held == 0


def test_a_child_that_dies_after_a_picture_has_a_code(monkeypatch):
    monkeypatch.setattr(process, "_START", process._START.replace("main()", "").rstrip("; ") + "; import sys, os; from rag_pipeline.convert import child, messages\n"
                        "def run(data, kind, limits, pictures):\n    pictures.read(b'x')\n    os._exit(3)\nchild.run = run; child.main()")
    with pytest.raises(ConvertError, match="CONVERT_FAILED"):
        converted(pdf(SCAN), Reader())


def test_what_was_read_does_not_leak_through_a_wrong_answer(monkeypatch, capfd):
    monkeypatch.setattr(process, "dump_blocks", lambda blocks: json.dumps([{"text": "유출표시", "no": 1}]).encode())
    with pytest.raises(ConvertError) as failed:
        converted(pdf(SCAN), Reader())
    assert failed.value.args == ("DATA:CONVERT_FAILED",) and "".join(capfd.readouterr()) == ""
