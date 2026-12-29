"""번호의 낱말이 표의 열 이름에만 있을 때와, 번호처럼 보이는 날짜 · 다른 번호. 번호와 이름은 모두 지어낸 것."""
import time

import pytest
from convert_files import docx, tbl

from rag_pipeline.convert.errors import Limits
from rag_pipeline.convert.read import run
from rag_shared.cleanse import Bars, cleanse, find_pii, reason_pii
from rag_shared.policy_settings import DEFAULTS

RRN, LICENCE, CARD, ACCOUNT, PASSPORT = ("resident_registration_number", "driver_license_number", "card_number", "account_number", "passport_number")


def found(text):
    return [(one.kind, text[one.start:one.end]) for one in find_pii(text)]


def table(*rows):
    head, *rest = [f"| {row} |" for row in rows]
    return "\n".join([head, "|" + " --- |" * (head.count("|") - 1), *rest])


@pytest.mark.parametrize("name, number, kind", [
    ("면허번호", "11-22-333333-44", LICENCE), ("여권번호", "M12345678", PASSPORT), ("계좌번호", "110-234-567890", ACCOUNT), ("입금 계좌", "11023456789012", ACCOUNT), ("법인카드", "4111111111111111", CARD)])
def test_the_name_of_the_column_tells_what_the_number_is(name, number, kind):
    rows = [f"{who} | {number} | 본인이 신청하고 부서장이 확인함" for who in ("홍길동 과장", "김철수 대리")]
    assert found(table(f"성명 | {name} | 비고", *rows)) == [(kind, number)] * 2
    assert found(table("성명 | 자재 코드 | 비고", *rows)) == []


def test_a_word_table_is_read_the_same():
    body = run(docx("제1조(운전자)", tbl(("성명", "면허번호", "차량"), ("홍길동", "11-22-333333-44", "승합"), ("김철수", "12-22-444444-44", "승용"))), "docx", Limits(300, 60)).markdown
    assert found(cleanse(body)) == [(LICENCE, "11-22-333333-44"), (LICENCE, "12-22-444444-44")]


LEDGER = table("접수번호 | 순번 | 거래일자 | 은행명 | 계좌번호 | 입금자명 | 입금금액 | 처리 시각",
               "2026-0115-001 | 1 | 2026-01-15 | 신한은행 | 110-234-567890 | 홍길동 | 150,000 | 2026-01-15 13:20", "2026-0116-002 | 2 | 2026-01-16 | 국민 | 123456-04-123456 | 김철수 | 1298000 | 2026-01-16 09:05",
               "2026-0117-003 | 3 | 2026-01-17 | 농협 | 352012-01-123456 | 이영희 | 98,000 | 2026-01-17 10:00")


def test_only_the_accounts_of_a_ledger_are_found():
    """접수번호 · 순번 · 거래일자 · 금액 · 시각은 아님. 국민은행의 옛 꼴처럼 하이픈의 자리가 날짜와 겹치는 계좌(`352012-01-12…`)는 계좌."""
    assert found(LEDGER) == [(ACCOUNT, "110-234-567890"), (ACCOUNT, "123456-04-123456"), (ACCOUNT, "352012-01-123456")]


@pytest.mark.parametrize("text", [
    table("거래처 | 법인등록번호 | 비고", "가나상사 | 110111-1234567 | 본점이 있는 곳을 확인함", "다라상사 | 110111-8234567 | 없음"), "법인등록번호 110111-1234567", "| 법인등록번호 | 110111-7654321 |", "법인번호: 1101111234567", "법인 등록번호(110111-1234567)"])
def test_a_number_of_a_company_is_not_a_persons(text):
    assert found(text) == []


@pytest.mark.parametrize("text", [
    table("성명 | 주민등록번호(법인등록번호)", "홍길동 | 900101-1234567"), "주민등록번호/법인등록번호: 900101-1234567", "법인등록번호는 없음. 대표 900101-1234567", table("법인등록번호 | 대표 주민번호", "110111-1234567 | 900101-1234567")])
def test_a_persons_number_beside_the_words_of_a_company_is_still_found(text):
    assert found(text) == [(RRN, "900101-1234567")]


@pytest.mark.parametrize("rows, number", [
    (("성명 | 결제 계좌 |", "성명 | 은행 | 번호", "홍길동 | 신한 | 110-234-567890"), "110-234-567890"),  # 옆으로 합친 머리: 변환기가 뒤 열의 이름을 비움
    (("성명 | 결제 계좌 은행 | 번호", "성명 | 은행 | 번호", "홍길동 부장 직무대리 | 신한 | 110-234-567890"), "110-234-567890"),  # 두 줄 머리를 첫 줄에 접음
    (("성명 | 계좌번호 | 비고", "홍길동 | 신한 | 110-234-567890 | 본인 확인을 마침"), "110-234-567890")])  # 줄마다 칸 수가 다름
def test_the_whole_first_row_is_read_when_the_column_has_no_name(rows, number):
    assert found(table(*rows)) == [(ACCOUNT, number)]


def test_a_number_split_over_two_cells_is_named_by_the_column_it_starts_in():
    assert found(table("성명 | 계좌번호 앞자리 | 뒷자리", "홍길동 과장 | 110-234- | 567890")) == [(ACCOUNT, "110-234- | 567890")]


def test_a_cell_with_a_bar_in_it_and_a_table_without_outer_bars():
    assert found("성명 | 별명 | 여권번호\n--- | --- | ---\n홍길동 | 가\\|나 | M12345678 ") == [(PASSPORT, "M12345678")]
    assert found("여권번호 | 비고\n--- | ---\n없음 | 없음\n\n표 뒤에 나오는 자재의 코드는 M12345678 이다") == []  # 표 밖


@pytest.mark.parametrize("text", ["은행 점검 시간은 2026-01-15 23:30 부터 2026-01-16 04:30 까지이다.", "은행 송금 확인 2026-01-15 13:20", "계좌 변경 신청 2026-01-15 10:30 접수분 반영", "| 1 | 은행 | 2026-01-01 | 12-34 |"])
def test_a_date_joined_to_the_number_beside_it_is_not_an_account(text):
    assert found(text) == [] == reason_pii(text, DEFAULTS["input_pii_policy"].block_types, Bars())[1]


def test_digits_that_only_run_through_a_date_are_an_account():
    for number in ("2012-01-123456", "32012-01-12-345"):  # 뒤나 앞의 숫자가 날짜에 바로 이어짐
        assert found(f"계좌 {number}") == [(ACCOUNT, number)]


@pytest.mark.parametrize("after", ["\n원천징수 세액을 뺀 금액을 보냅니다.", "\n\n원본 영수증은 재무팀에 냅니다.", " 원화 보통예금"])
def test_an_account_before_a_word_that_starts_with_won(after):
    assert found("입금 계좌: 신한은행 110-234-567890" + after) == [(ACCOUNT, "110-234-567890")] and found("입금 계좌: 11023456789012\n원본") == [(ACCOUNT, "11023456789012")]
    assert found("입금액 1500000000원") == found("입금액 1500000000 원") == []


@pytest.mark.parametrize("text, kind, number", [
    ("계 좌 번 호 : 110-234-567890", ACCOUNT, "110-234-567890"), ("여 권 번 호 : M12345678", PASSPORT, "M12345678"), ("면 허 번 호 : 11-22-333333-44", LICENCE, "11-22-333333-44"), ("카 드 번 호 4111111111111111", CARD, "4111111111111111"),
    ("금 융 기 관 계 좌 번 호 ( 본 인 명 의 ) : 110-234-567890", ACCOUNT, "110-234-567890"), ("110-234-567890 ( 홍 길 동 대 리 님 의 예 금 주 )", ACCOUNT, "110-234-567890"),  # 앞뒤 20자에서 잘리는 이름표
    ("계  좌  번  호  :  110-234-567890", ACCOUNT, "110-234-567890"),
    (table("성 명 | 계 좌 번 호 | 비 고", "홍길동 재무팀 과장 | 110-234-567890 | 본인"), ACCOUNT, "110-234-567890"), (table("성 명 | **면 허 번 호** | 비 고", "홍길동 재무팀 과장 | 11-22-333333-44 | 본인"), LICENCE, "11-22-333333-44"),
    (table("결 제 계 좌 | 번 호 | 비 고", "신한 홍길동 재무팀 과장 | 110-234-567890 | 본인"), ACCOUNT, "110-234-567890")])
def test_a_label_with_its_letters_set_apart_is_read_together(text, kind, number):
    assert found(text) == [(kind, number)]


@pytest.mark.parametrize("text", [
    "법 인 등 록 번 호 : 110111-1234567", table("상 호 | 법 인 등 록 번 호", "가나상사 본점 | 110111-1234567"), "은행 접 수 번 호 : 2026-0115-001", table("은행 | 접 수 번 호", "신한 | 2026-0115-001"),
    "직원은 행정 업무 2026-0115-001", "2026-0115-001 직원은 행정 업무를 맡음", "각 부서는 여 권역의 코드 M12345678"])
def test_letters_set_apart_do_not_make_another_word(text):
    assert found(text) == []


@pytest.mark.parametrize("title", ["직원 계좌 현황", "직원 현황"])
def test_a_title_in_the_first_row_is_not_the_names_of_the_columns(title):
    """변환기는 옆으로 다 합친 첫 줄을 첫 칸에만 적고 접지 않음. 계좌가 아닌 열은 제목에 `계좌` 가 있어도 걸리지 않음."""
    text = table(f"{title} |  |  |  | ", "순번 | 거래일자 | 성명 | 전표 | 계좌번호", *[f"{n} | 2026-01-1{n} | 홍길동 재무팀 과장 | 2026-0115-00{n} | 110-234-56789{n}" for n in (1, 2, 3)])
    assert found(text) == [(ACCOUNT, f"110-234-56789{n}") for n in (1, 2, 3)]


def test_a_title_over_numbers_without_names_still_tells_what_they_are():
    """이름의 줄이 없는 표와, 한 이름이 두 열을 덮은 표. 한 열인 표의 첫 줄은 제목이 아니라 이름."""
    rows = [f"홍길동 재무팀 과장 직무대리 | 110-234-56789{n}" for n in (1, 2)]
    assert found(table("직원 계좌 현황 | ", *rows)) == [(ACCOUNT, f"110-234-56789{n}") for n in (1, 2)]
    assert found(table("여권번호", "없음", "아직 신청하지 않아 확인하지 못함", "M12345678")) == [(PASSPORT, "M12345678")]


NUMBER = "110-234-567890"


@pytest.mark.parametrize("text, count", [
    (table("성명 | 비고 | 계좌번호", *[f"홍길동 과장 | 재무팀에서 확인함 | {NUMBER}"] * 20_000), 20_000),
    (table(" | ".join(["계좌번호"] * 20_000), " | ".join([NUMBER] * 20_000)), 20_000),  # 옆으로 긴 표
    (table(" | ".join(["계좌", *["번호"] * 20_000]), " | ".join(["신한", *[NUMBER] * 20_000])), 20_000),  # 이름이 없는 열이 많은 표
    (table("비고 | 계좌번호", "없음 | " + f"{NUMBER} 재무팀에서 모두 확인한 번호이고 " * 15_000), 15_000),  # 한 칸에 많은 번호
    (table("계좌" + "가" * 300_000 + " | 비고", *[f"{NUMBER} | 재무팀에서 확인한 번호임"] * 5_000), 5_000)])  # 긴 첫 줄
def test_a_large_table_is_read_in_time(text, count):
    """표나 줄을 번호마다 나누면 수십 초."""
    started = time.perf_counter()
    assert len(find_pii(text, kinds=["account_number"])) == count and time.perf_counter() - started < 5
