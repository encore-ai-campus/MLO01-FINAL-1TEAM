"""직함 목록에 없는 낱말이 이름과 급여 사이에 있어도 특정 사람의 급여로 봄(2026-12-29 사용자: 직함 목록에 기대지 않게). 이름은 모두 지어낸 것."""
import time

import pytest
from masking import mask_kinds
from test_salary_table import table

from rag_shared.cleanse import cleanse
from rag_shared.person_names import people


def masked(text):
    return mask_kinds(cleanse(text), ["salary"])[0]


@pytest.mark.parametrize("text", [
    "김민준 매니저의 연봉은 5,200만 원이다.", "김민준 매니저 연봉 5,200만 원", "김민준 매니저는 연봉 5,200만 원을 받는다.", "김민준 PM의 급여 5,200만 원", "김민준 본인의 2026년 연봉은 5,200만 원이다.", "김민준  매니저의  상반기 상여 5,200만 원",
    "지원자 김민준 연봉 5,200만 원", "담당자 김민준 매니저의 연봉 5,200만 원", "남궁민수 매니저의 연봉 5,200만 원", "이민서 매니저의 연봉 5,200만 원", "김지은 매니저의 연봉 5,200만 원", "박준형 매니저의 연봉 5,200만 원",
    table("대상 | 연봉", "김민준 매니저 | 5,200만 원"), table("구분 | 김민준 매니저 | 합계", "연봉 | 5,200만 원 | 5,200만 원"), table("담당자 | 수당", "김지은 매니저 | 5,200만 원"),
    "김민준 매니저\n\n" + table("기본급 | 비고", "5,200만 원 | 월")])
def test_a_clear_name_with_a_word_after_it_is_a_person(text):
    assert masked(text) == cleanse(text).replace("5,200만 원", "[급여]")


@pytest.mark.parametrize("text", [
    "매니저의 연봉 상한은 5,200만 원이다.", "근로자 본인의 급여 300만 원을 넘지 않는다.", "신규 매니저 채용 시 급여 300만 원", "우수한 직원의 급여 300만 원", "공정한 기준의 급여 300만 원", "정해진 기준의 급여 300만 원",
    "기준이 되는 급여 300만 원", "기준은 매월 급여 300만 원", "지원은 직원 급여 300만 원까지", "신고가 늦은 급여 300만 원", "조정은 직원 급여 300만 원부터", "이상은 매니저 급여 300만 원이다.", "주재원 매니저의 급여 300만 원",
    table("직급 | 연봉", "선임 매니저 | 5,200만 원", "수석 매니저 | 7,200만 원"), table("대상 | 연봉", "우수한 직원 | 5,200만 원", "기준이 되는 | 300만 원"), table("구분 | 수당", "하반기 지급분 | 300,000원", "정규직 사원 | 200,000원"),
    "정해진 기준\n\n" + table("기본급 | 비고", "300만 원 | 월")])
def test_a_rule_without_a_person_stays(text):
    assert masked(text) == cleanse(text)


@pytest.mark.parametrize("rows", [("김합성 과장 급여 | 5,200만 원",), ("구분 | 연봉", "김합성 과장 | 5,200만 원"), ("이름 없는 표 | 급여", "강 대리 | 5,200만 원"), ("비고 | 상여", "팀장 표가온 | 5,200만 원")])
def test_a_name_with_a_title_in_a_cell_is_hidden(rows):
    """저절로 가리는 곳에는 명부가 없어, 표에서도 이름의 꼴이면 사람."""
    text = table(*rows)
    assert masked(text) == text.replace("5,200만 원", "[급여]")


def test_a_rare_name_needs_a_title():
    assert masked("탁봄 매니저의 연봉은 5,200만 원") == "탁봄 매니저의 연봉은 5,200만 원"
    assert not people().is_clear_name("탁봄매니저", "탁봄 매니저") and people().is_clear_name("김민준매니저", "김민준 매니저")


@pytest.mark.parametrize("text", [
    "연봉 1원 " + "김민준 매니저 " * 20_000, "연봉 1원 김민준" + " " * 100_000 + "끝", "연봉 1원 김민준 매니저" + " " * 100_000 + "끝", "연봉 1원 " + "김민준" * 40_000, "연봉 1원 김민준 매니저 " + "월 " * 50_000,
    "연봉 1원 " + "김민준 " * 40_000, table("대상 | 연봉", *["김민준 매니저 | 5,200"] * 5_000), "김민준" + " " * 50_000 + "|" + "김민준 " * 20_000])
def test_a_long_text_takes_time_in_step_with_its_length(text):
    started = time.process_time()
    masked(text)
    assert time.process_time() - started < 2
