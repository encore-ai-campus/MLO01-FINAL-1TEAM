"""가린 뒤 남은 번호를 다시 찾는 규칙: 칸 · 줄 · 자간으로 나뉜 번호는 종류만 알리고, 금액 · 비율 · 연도는 알리지 않음."""
import pytest

from rag_pipeline.convert.errors import NOTICE, Notices
from rag_pipeline.convert.pii_left import note_pii_left
from rag_shared.cleanse import mask_pii


def left(text):
    notices = Notices()
    note_pii_left(mask_pii(text)[0], notices)
    assert all(NOTICE.fullmatch(code) for code in notices.codes())
    return notices.codes()


@pytest.mark.parametrize("text, codes", [
    ("| 1 | 홍길동 | 010 | 1234 | 5678 |\n| 2 | 김철수 | 010 | 2345 | 6789 |", ("WARN:CONVERT_PII_PHONE_NUMBER:2",)),
    ("| 1 | 010 | 1234 | 5678 |\n| 2 | 010 | 2345 | 6789 |", ("WARN:CONVERT_PII_PHONE_NUMBER:2",)),  # 연번 바로 옆
    ("| 1 | 010- | 1234-5678 |\n| 2 | 010- | 2345-6789 |", ("WARN:CONVERT_PII_PHONE_NUMBER:2",)),
    ("| 1 | 010 | -1234-5678 |", ("WARN:CONVERT_PII_PHONE_NUMBER:1",)),
    ("| 1 | 900101- | 1234567 |", ("WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1",)),
    ("| 1 | 900101 | - | 1234567 |", ("WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1",)),
    ("연락처-01012345678", ("WARN:CONVERT_PII_PHONE_NUMBER:1",)),
    ("연락처 01012345678", ("WARN:CONVERT_PII_PHONE_NUMBER:1",)),
    ("연락처 0 1 0 - 1 2 3 4 - 5 6 7 8", ("WARN:CONVERT_PII_PHONE_NUMBER:1",)),
    ("| 홍길동 | 900101 | 1234567 |", ("WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1",)),
    ("국민은행 계좌 123456-04-\n654321", ("WARN:CONVERT_PII_ACCOUNT_NUMBER:1",)),
    ("| 카드 | 4111 | 1111 | 1111 | 1111 |", ()),  # 하이픈 없는 카드 번호는 금액 표와 가르지 못함
])
def test_split_numbers_are_named_by_kind(text, codes):
    assert left(text) == codes


@pytest.mark.parametrize("text", [
    "연락처 010-1234-5678",  # 이미 가림
    "| 1급 | 150,000 | 10 |\n| 2급 | 120,000 | 10 |", "| 2024 | 2025 | 2026 |\n| 1010 | 1234 | 5678 |",
    "100분의 5\n16. 장비 유지ㆍ보수 용역", "시행일 2027. 1. 1\n2. 경과조치", "",
    "| 2026-01-01 | 1234567 |", "문서번호 제2026-010-1234-5678호"])
def test_amounts_rates_and_years_are_not_named(text):
    assert left(text) == ()
