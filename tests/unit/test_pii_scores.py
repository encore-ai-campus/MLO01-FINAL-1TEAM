"""번호의 점수(계획 8.3): 꼴만 맞을 때 · 그 종류의 낱말이 곁에 있을 때 · 다른 번호의 이름이 있을 때. 번호는 모두 지어낸 것."""
import pytest

from rag_shared.cleanse import NUMBERS, Bars, find_pii
from rag_shared.policy_settings import DEFAULTS

POLICY = DEFAULTS["input_pii_policy"]
RRN, LICENCE, CARD, ACCOUNT, PASSPORT, PHONE = NUMBERS


def found(text, least=POLICY.document_score):
    return [(one.kind, text[one.start:one.end], one.score) for one in find_pii(text, Bars(least=least), NUMBERS)]


@pytest.mark.parametrize("kind, number, shape_only, word, named", [
    (RRN, "900101-1234567", 0.5, "주민등록번호", 0.85), (RRN, "900101-5234567", 0.5, "외국인등록번호", 0.85), (CARD, "9563-2122-3307-9244", 1.0, "카드", 1.0), (CARD, "4111111111111111", 0.3, "카드", 1.0),
    (PHONE, "010-2345-6789", 0.4, "연락처", 0.75), (PASSPORT, "M123A4567", 0.1, "여권", 0.45), (PASSPORT, "M12345678", 0.05, "여권", 0.4), (LICENCE, "11-22-333333-44", 0.05, "면허", 0.4),
    (LICENCE, "서울 22-333333-44", 0.4, "면허", 0.75), (ACCOUNT, "110-234-567890", 0.05, "계좌", 0.4), (ACCOUNT, "11023456789012", 0.01, "계좌", 0.4)])
def test_the_score_of_each_shape(kind, number, shape_only, word, named):
    assert found(f"참고 {number} 끝", 0.01) == [(kind, number, shape_only)] and found(f"{word} {number} 끝") == [(kind, number, named)]
    assert found(f"| 이름 | {word}번호 |\n|---|---|\n| 가나다라마바사아자차카타파하 가나다 | {number} |") == [(kind, number, named)]


@pytest.mark.parametrize("number", ["4111111111111111", "M12345678", "M123A4567", "11-22-333333-44", "110-234-567890", "11023456789012"])
@pytest.mark.parametrize("name", ["문서번호", "주문 번호", "사업자등록번호", "품목 코드", "제품번호", "자산 번호", "모델 번호", "부품코드", "법인번호"])
def test_a_number_with_another_name_is_not_personal(name, number):
    assert found(f"{name} {number}", 0.01) == [] and found(f"계좌와 여권과 면허와 카드 안내. {name}: {number}", 0.01) == []


@pytest.mark.parametrize("text", [
    "총무팀 02-123-4567\n2. 신청 방법", "| 내선 | 전화 |\n|---|---|\n| 1234 | 02-123-4567 |", "법인등록번호 110111-1234567", "(주)가나 (123-45-67890)", "| 1000000 | -500000 |", "대표 1588-1234", "070-1234-5678", "+82-2-123-4567",
    "R20260101", "S20261229", "품목 코드 A12345678", "A12345678", "시행 2026-01-15 13:20", "https://www.law.go.kr/LSW/admRulLsInfoP.do?admRulSeq=2100000248758"])
def test_a_document_is_not_held_for_these(text):
    """꼴만 맞아도 검수로 보내는 문서의 기준에서도: 유선 전화 · 사업자와 법인의 번호 · 금액 · 날짜 꼴의 코드."""
    assert found(text) == []


def test_a_higher_score_is_not_covered_by_a_lower_one():
    assert found("연락처 +82-10-1234-5678") == [(PHONE, "+82-10-1234-5678", 0.75)] and found("12-345678-90 과 010-2345-6789") == [(ACCOUNT, "12-345678-90", 0.05), (PHONE, "010-2345-6789", 0.4)]


def test_a_number_that_is_split_needs_its_word():
    assert found("| 110 | 234567 | 890 |") == [] and found("| 010 | 2345 | 6789 |") == [(PHONE, "010 | 2345 | 6789", 0.4)]


def test_the_passport_of_another_country_needs_its_word():
    assert [score for _, _, score in found("여권번호 E12345678")] == [0.4] and found("E12345678", 0.01) == []


def test_places_hidden_without_a_person_keep_their_bar():
    text = "참고 110-234-567890 · M12345678 · 4111111111111111 · 11-22-333333-44"
    assert found(text, POLICY.hides.least) == [] and len(found(text)) == 4
