"""줄 나누기와 숫자 뽑기: 같은 일에 다른 숫자를 적은 두 줄."""
import pytest

from rag_shared.clause_numbers import Line, Weights, likeness, lines_of, numbers


@pytest.mark.parametrize("text, found", [
    ("건당 **100만 원 초과 ~ 1,000만 원 이하**", {"금액": {1e6, 1e7}}), ("100만~300만 원", {"금액": {1e6, 3e6}}), ("12,000원 또는 1만 원", {"금액": {12000, 10000}}),
    ("3억 원", {"금액": {3e8}}), ("USD 50", {"금액": {("USD", 50)}}), ("10% 이내", {"비율": {10}}), ("100분의 15", {"비율": {15}}),
    ("익월 5영업일", {"날짜": {(5, "영업일")}}), ("매월 10일", {"날짜": {(10, "일")}}), ("14일 이내", {"기한": {(14, "일")}}),
    ("7~10영업일", {"기한": {(7, "영업일"), (10, "영업일")}}), ("16:00", {"시각": {960}}), ("15시간 · 9시까지", {"기한": {(15, "시간")}, "시각": {540}}), ("최대 4회", {"횟수": {4}}),
    ("제3조", {}), ("IT-FIN-008 을 따른다", {}), ("2025년 2월 14일 시행", {}), ("v2.4", {}), ("SEV 1", {}), ("3단계", {}), ("1. 목적", {}),
])
def test_values_are_read_with_their_kind_and_numbers_that_are_not_values_are_left_out(text, found):
    assert numbers(text) == found


def test_a_table_row_carries_its_header_and_prose_is_cut_into_sentences():
    text = "식대는 1만 원이다. 초과하면 승인을 받는다.\n\n| 구분 | 금액 |\n|---|---|\n| 결혼 | 50만 원 |\n| 출산 | 30만 원 |\n뒤의 글"
    assert [(line.text, line.head) for line in lines_of(text)] == [
        ("식대는 1만 원이다.", ""), ("초과하면 승인을 받는다.", ""), ("| 결혼 | 50만 원 |", "| 구분 | 금액 |"), ("| 출산 | 30만 원 |", "| 구분 | 금액 |"), ("뒤의 글", "")]


@pytest.mark.parametrize("mine, theirs, kinds", [
    ("점심 1만 원", "점심 12,000원", ["금액"]), ("할인 10%", "할인 10% · 15%", []), ("10%", "10일", []), ("할인 없음", "할인 10%", []), ("5일, 10%", "7일, 20%", ["기한", "비율"]),
])
def test_two_lines_differ_only_when_a_kind_both_speak_of_shares_no_value(mine, theirs, kinds):
    assert Line(mine).differs_from(Line(theirs)) == Line(theirs).differs_from(Line(mine)) == kinds


def test_the_digest_follows_the_row_and_its_header_but_not_its_neighbours():
    row = lines_of("| 구분 | 금액 |\n| 결혼 | 50만 원 |\n| 출산 | 30만 원 |")[0]
    assert row.sha256 == lines_of("| 구분 | 금액 |\n| 결혼 | 50만 원 |\n| 출산 | 40만 원 |")[0].sha256
    assert row.sha256 not in {lines_of(text)[0].sha256 for text in ("| 구분 | 금액 |\n| 결혼 | 60만 원 |", "| 구분 | 한도 |\n| 결혼 | 50만 원 |")}


def test_a_rare_word_counts_more_and_without_weights_every_word_counts_the_same():
    corpus = ["직원은 신청한다. 직원은 승인한다. 직원은 보고한다. 식대를 준다."]
    weights, equal = Weights.of(corpus), Weights()
    common, rare, asked = Line("직원 10일"), Line("식대 10일"), Line("직원 식대 5일")
    assert weights.lines == 4
    assert likeness(weights.vector(asked), weights.vector(rare)) > likeness(weights.vector(asked), weights.vector(common)) > 0
    assert likeness(equal.vector(asked), equal.vector(rare)) == likeness(equal.vector(asked), equal.vector(common))
    assert likeness(equal.vector(rare), equal.vector(rare)) == pytest.approx(1)
    assert equal.vector(Line("10%")) == {} and weights.vector(Line("처음 보는 말"))
