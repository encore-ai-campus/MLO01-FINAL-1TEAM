"""걸린 자리의 목록(`cleanse.find_pii`): 자리가 받은 글의 것인지, 갈라진 번호가 한 건인지, 두어야 하는 수를 두는지. 번호와 이름은 모두 지어낸 것."""
import unicodedata

import pytest
from test_long_text_speed import cpu_limit  # noqa: F401 (고정물)

from rag_shared.cleanse import LABELS, Bars, find_pii, hide, labelled, without_format_characters

RRN, ACCOUNT, PHONE, CARD = "resident_registration_number", "account_number", "phone_number", "card_number"


def found(text, *, titles=()):
    return [(one.kind, text[one.start:one.end]) for one in find_pii(text, Bars(titles))]


@pytest.mark.parametrize("text, want", [
    ("| 1 | 홍길동 | 010 | 1234 | 5678 |\n| 2 | 김철수 | 010 | 2345 | 6789 |", [(PHONE, "010 | 1234 | 5678"), (PHONE, "010 | 2345 | 6789")]),
    ("| 1 | 010 | 1234 | 5678 |\n| 2 | 010 | 2345 | 6789 |", [(PHONE, "010 | 1234 | 5678"), (PHONE, "010 | 2345 | 6789")]),  # 연번 바로 옆
    ("| 1 | 010- | 1234-5678 |", [(PHONE, "010- | 1234-5678")]), ("| 1 | 010 | -1234-5678 |", [(PHONE, "010 | -1234-5678")]),
    ("| 1 | 900101- | 1234567 |", [(RRN, "900101- | 1234567")]), ("| 1 | 900101 | - | 1234567 |", [(RRN, "900101 | - | 1234567")]),
    ("연락처-01012345678", [(PHONE, "01012345678")]), ("연락처 0 1 0 - 1 2 3 4 - 5 6 7 8", [(PHONE, "0 1 0 - 1 2 3 4 - 5 6 7 8")]),
    ("연락처 010-\n1234-5678 입니다", [(PHONE, "010-\n1234-5678")]), ("| 9001 | 01-1234567 |", [(RRN, "9001 | 01-1234567")]),
    ("국민은행 계좌 123456-04-\n654321", [(ACCOUNT, "123456-04-\n654321")]), ("| 카드 | 4111 | 1111 | 1111 | 1111 |", [(CARD, "4111 | 1111 | 1111 | 1111")])])
def test_a_number_that_is_split_is_one_place_from_its_first_digit_to_its_last(text, want):
    assert found(text) == want


@pytest.mark.parametrize("text", [
    "| 1급 | 150,000 | 10 |\n| 2급 | 120,000 | 10 |", "| 2024 | 2025 | 2026 |\n| 1010 | 1234 | 5678 |",
    "100분의 5\n16. 장비 유지ㆍ보수 용역", "시행일 2027. 1. 1\n2. 경과조치", "", "| 2026-01-01 | 1234567 |", "문서번호 제2026-010-1234-5678호",
    "| 은행 | 2026 | 120000 | 350000 |", "계좌 안내는 별도 공지를 참고하시고 문의는 110-123-456789"])
def test_amounts_rates_and_years_stay(text):
    assert found(text) == []


def test_places_are_those_of_the_text_that_was_given():
    """이모지 · 한글 조합 문자 · 보이지 않는 글자 · 주석이 앞이나 가운데에 있어도."""
    jamo = unicodedata.normalize("NFD", "담당자 연락처")
    text = f"🙂👩‍👩‍👧 {jamo} 010-1234-5678\n<!-- 메모 --> 주민 900101<!-- x -->-1234567, 계좌 110\u200b-123-456789 끝"
    assert found(text) == [(PHONE, "010-1234-5678"), (RRN, "900101<!-- x -->-1234567"), (ACCOUNT, "110\u200b-123-456789")]
    plain = without_format_characters(text)
    assert [kind for kind, _ in found(plain)] == [PHONE, RRN, ACCOUNT] and "\u200b" not in plain


def test_every_kind_in_one_text_in_the_order_of_the_text():
    text = ("탁봄 매니저 연봉 5,200만 원, 연락처 010-1234-5678.\n여권 M12345678 · 면허 11-22-333333-44 · 카드 9563-2122-3307-9244\n"
            "국민은행 123456-01-123456 과 우체국 98765432109876\n900101-1234567 · 외국인 900101-5234567")
    places = found(text, titles=("매니저",))
    assert [kind for kind, _ in places] == ["salary", PHONE, "passport_number", "driver_license_number", CARD, ACCOUNT, ACCOUNT, RRN, RRN]
    assert {kind for kind, _ in places} == set(LABELS) and places[0][1] == "5,200만 원"
    assert labelled(text, find_pii(text, Bars(("매니저",)))).count("[") == 9


@pytest.mark.parametrize("text, hidden", [
    ("계좌 110-234-567890 끝", "계좌 ●●●-●●●-●●●●●● 끝"), ("| 홍 | 900101 | 1234567 |", "| 홍 | ●●●●●● | ●●●●●●● |"), ("전화 010\n1234\t5678", "전화 ●●●\n●●●●\t●●●●"),
    ("홍길동 과장 연봉 1억 2,000만 원", "홍길동 과장 연봉 ●● ●●●●●● ●"), ("전화 010\u20131234\u00a05678 🙂", "전화 ●●●●●●●●●●●●● 🙂"), ("계좌번호 안내", "계좌번호 안내")])
def test_every_letter_is_hidden_and_the_lines_and_cells_stay(text, hidden):
    """경계 계약 5.5: 글자마다 `●`, 빈칸 · 줄바꿈 · `|` · `-` 는 둠. 하이픈 꼴의 다른 글자와 줄바꿈 없는 빈칸은 글자로 봄."""
    assert hide(text, find_pii(text)) == hidden and len(hidden) == len(text)


def test_offsets_follow_the_text_that_is_labelled():
    """가린 글에서 찾은 것을 원래 자리로 되돌릴 수 있음."""
    text = "계좌 110-123-456789 뒤의 글"
    offsets = list(range(len(text)))
    hidden = labelled(text, find_pii(text), offsets)
    at = hidden.index("뒤의")
    assert hidden == "계좌 [계좌번호] 뒤의 글" and text[offsets[at]:offsets[at + 3] + 1] == "뒤의 글"


@pytest.mark.parametrize("text, want", [
    ("+82 | 10 | 1234 | 5678", [(PHONE, 0, 22)]),
    ("연락처 +82 | 10 | 1234 | 5678 끝", [(PHONE, 4, 26)]),
    ("900101 | 1234567", [(RRN, 0, 16)]),
    ("| 900101 | 1234567 |", [(RRN, 2, 18)]),
])
def test_pipe_split_numbers_preserve_kind_and_offsets(text, want):
    assert [(one.kind, one.start, one.end) for one in find_pii(text)] == want


@pytest.mark.parametrize("text", [
    "주민번호 " + "900101 " * 30_000, "| 1 " * 60_000, "010" + " " * 200_000 + "x", "계좌 " + "1-" * 60_000,
    "9" * 200_000, "+82" + " |" * 60_000, "010" + " |" * 60_000, "단위: 백만원\n+82" + " |" * 60_000])
def test_long_runs_do_not_take_long(text, cpu_limit):  # noqa: F811
    find_pii(text)


@pytest.mark.parametrize("text", [
    "홍길동은 급여 5,200만원을 받습니다 " + "a" * 78 + " ",
    "성명: 홍길동\n" + "연봉 확정 금액 5,200만원 " + "a" * 33 + " ",
])
def test_trailing_space_trimming_still_detects_boundary_salary(text):
    assert [kind for kind, _ in found(text)] == ["salary"]
