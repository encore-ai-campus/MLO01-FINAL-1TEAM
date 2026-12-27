"""퇴사자 폐기: 글에서 값을 찾고 가리기. 되돌릴 수 없으므로 다른 사람의 것 · 흔한 글을 건드리지 않는지부터 봄. 값은 모두 지어낸 것."""
import pytest

from rag_pipeline.offboarding.values import MARK, Finder, is_certain, redacted_hash
from rag_shared.version_header import render_header, split_header

EMAIL, NUMBER = "kim@example.com", "e01234"
FINDER = Finder({EMAIL, NUMBER})


@pytest.mark.parametrize("text, left", [
    ("문의: kim@example.com", f"문의: {MARK}"),
    ("kim@example.com으로 보냅니다.", f"{MARK}으로 보냅니다."),  # 조사가 붙음
    ("담당자kim@example.com에게", f"담당자{MARK}에게"),
    ("KIM@Example.COM, Kim@example.com.", f"{MARK}, {MARK}."),  # 대소문자, 문장 끝의 점
    ("[메일](mailto:kim@example.com)", f"[메일](mailto:{MARK})"),
    ("**kim@example.com** _kim@example.com_ <kim@example.com>", f"**{MARK}** _{MARK}_ <{MARK}>"),
    ("kim\\@example\\.com", MARK),  # Markdown 의 역슬래시
    ("ｋｉｍ＠ｅｘａｍｐｌｅ．ｃｏｍ", MARK),  # 전각
    ("ki\u200bm@example.com", MARK),  # 보이지 않는 글자
    ("https://example.com/?to=kim%40example.com&x=1", f"https://example.com/?to={MARK}&x=1"),
    ("사번 E01234, e01234는", f"사번 {MARK}, {MARK}는"),
    ("가(E01234)나", f"가({MARK})나"),
])
def test_the_value_is_replaced_wherever_it_stands_alone(text, left):
    assert FINDER.found(text) and FINDER.redact(text) == left and not FINDER.found(left)


@pytest.mark.parametrize("text", [
    "akim@example.com", "first.kim@example.com", "first-kim@example.com", "a+kim@example.com", "first\\_kim@example.com",
    "kim@example.com.kr", "kim@example.community", "kim@example.com-old.net", "kim@example.org",
    "AE01234", "E012345", "2026-E01234", "E01234-01", "E01234@example.org", "e01234.pdf", "김@example.com", "", MARK])
def test_another_person_or_another_number_is_left_alone(text):
    assert not FINDER.found(text) and FINDER.redact(text) == text


@pytest.mark.parametrize("value, certain", [
    ("kim@example.com", True), ("e01234", True), ("hr-2024-017", True), ("40120017", True), ("19991399", True),
    ("finance", False),  # 낱말
    ("kim", False), ("a4", False), ("hr01", False),  # 짧음
    ("1024", False), ("150000", False), ("2026121", False),  # 금액 · 연월과 겹침
    ("20240115", False),  # 날짜
    ("kim@", False), ("@", False), ("kim@localhost", False), ("김철수12", False), ("٠١٢٣٤٥٦٧", False)])
def test_a_value_that_can_be_an_ordinary_word_is_not_looked_for(value, certain):
    assert is_certain(value) is certain


def test_no_value_finds_nothing_and_no_value_is_shown():
    assert Finder(()).redact("kim@example.com") == "kim@example.com" and not Finder(()).found("kim@example.com")
    assert EMAIL not in repr(FINDER)


def test_a_longer_value_that_starts_with_another_is_replaced_whole():
    finder = Finder({"e0123", "e0123@example.com"})
    assert finder.redact("e0123@example.com e0123") == f"{MARK} {MARK}"


HEAD = {"doc_id": "HR-001", "title": "휴가 안내: kim@example.com", "chapter_name": "문의 E01234", "allowed_depts": ["HR"], "security_level": "C",
        "effective_from": "2026-01-01", "source_org": 'kim@example.com "인사팀"', "source_url": "https://example.com/E01234", "confidence_score": 1.0}


def test_the_header_is_read_as_values_and_written_again():
    raw = render_header(HEAD) + "\n본문 kim@example.com\n"
    head, body = split_header(FINDER.redact_version(raw))
    assert body == f"\n본문 {MARK}\n"
    assert head == split_header(raw)[0] | {"title": f"휴가 안내: {MARK}", "chapter_name": f"문의 {MARK}", "source_org": f'{MARK} "인사팀"',
                                           "source_url": f"https://example.com/{MARK}"}


def test_a_header_without_the_value_keeps_every_byte():
    header = "---\n# 사람이 쓴 줄\ndoc_id: HR-001\ntitle:   휴가 안내\nother: 1\n---\n"
    assert FINDER.redact_version(header + "kim@example.com") == header + MARK
    assert FINDER.redact_version("머리말 없음 kim@example.com") == f"머리말 없음 {MARK}"


@pytest.mark.parametrize("broken", ["---\ntitle: [kim@example.com\n---\n본문", "---\n- kim@example.com\n---\n본문"])
def test_a_header_that_cannot_be_read_is_still_cleaned(broken):
    assert FINDER.redact_version(broken) == broken.replace(EMAIL, MARK)


def test_the_new_hash_follows_the_redacted_text():
    assert redacted_hash("a") != redacted_hash("b") and len(redacted_hash("가")) == 64
