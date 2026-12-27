"""가린 뒤에도 급여로 보이는 금액이 남았는지(하나라도 있으면 사람이 본 뒤에 게시). 이름은 지어낸 것."""
import pytest

from rag_shared.salary import salary_notices, tells_of_pay
from rag_shared.salary_left import pay_left


def table(*rows):
    return "\n".join(f"| {row} |" for row in rows)


@pytest.mark.parametrize("text", [
    table("이름 | 연봉", "홍산 | 370"), table("이름 | 연봉", "홍산 | 3700000"), table("성 명 | 급 여", "홍산 | 오천이백"), table("직급 | 연봉", "과장 | 5,200만 원"),  # 쉼표 없음 · 만원 단위 · 한글 · 기준표
    "이름,직급,연봉\n홍산,과장,5200", "성명\t월급\n홍산\t350", "- 이름: 홍산\n- 연봉: 5,200만 원", "<tr><th>연봉</th></tr>\n<tr><td>5200</td></tr>",
    "홍산의 연봉은 오천이백만원이다.", "월급은 삼백 오십만 원이다.", "연봉은 1.2억이다.", "연봉 협의를 마쳤다. 금액은 52,000,000원이다.", "홍산에게 52,000,000원을 준다. 이는 연봉이다.",
    "연봉 현황(단위: 백만원)\n\n" + table("이름 | 금액", "홍산 | 52"),
    "# 급여 현황\n\n## 인사팀\n\n" + table("이름 | 금액", "홍산 | 350"), "## 연봉 조정\n\n아래와 같다.\n\n## 재무팀\n\n" + table("이름 | 금액", "홍산 | 5200"),
    # 긴 글은 낱말이 앞뒤 문장에 있을 때도
    "인사팀은 여러 차례 만나 홍산과 연봉을 두고 이야기를 나누었고 마침내 두 쪽이 모두 만족하는 결론에 이르렀다. 합의한 금액은 회사의 사정과 본인의 바람을 함께 살펴 정한 52,000,000원이다.",
    table("구분 | 금액", "이정은 | 5,200만 원"), "이정은 과장, 연간 52,000,000원", "홍산 님은 5,200만 원을 받는다.",
    # 급여 낱말이 없어도 틀림없는 사람과 금액
    table("성명 | 금액", "홍산 | 52,000,000"), table("구분 | 금액", "홍길동 | 5,200만 원"), "홍길동 과장, 연간 52,000,000원", "이수민 씨에게 매월 350만 원을 준다.", "본인 홍길동은 월 300만 원에 일한다.", "홍길동 정산: 총 35,120,000원", "base_pay: 5200", "홍산의 年俸은 5200",
])
def test_what_looks_like_pay_is_left_for_a_person(text):
    assert pay_left("", text) == 1 and tells_of_pay(salary_notices("", text, 0))


@pytest.mark.parametrize("text", [
    "", "급여는 매월 25일에 지급한다.", "2026년 3월 급여일은 25일이다.", "제100조에 따라 임금을 지급한다.", "급여 규정(IT-HR-007/008)을 본다.", "임금의 100%를 지급하고 180일 안에 정산한다.",
    "급여 문의는 인사팀에 한다.\n\n## 제2조\n\n숙박비는 1박 100,000원이다.", table("숙소 | 한도", "호텔 | 300,000원"), "기획 실장은 500만 원까지 전결한다.", "유지보수 비용은 3,000,000원이다.", "지급여부는 3,000,000원을 넘는지로 정한다.",
    table("구분 | 급여 제도", "도입 | 2026"), "단위는 천원이다. 급여는 따로 정한다.", table("성명 | [급여]", "홍길동 | [급여]")])
def test_what_is_not_pay_is_published_as_before(text):
    assert pay_left("", text) == 0 and salary_notices("", text, 0) == ()


def test_the_title_counts_too():
    assert pay_left("홍산 연봉 5200만원 통지", "본문") == 1 == pay_left("2026년 3월 급여대장", table("성명 | 3월", "홍산 | 350"))
    assert pay_left("급여 규정", "매월 25일에 준다.") == 0


def test_the_places_are_counted_by_section():
    text = "\n\n".join(f"## 제{n}조 (임금)\n\n시급은 {n}2,000원이다." for n in range(1, 4)) + "\n\n## 제4조\n\n그 밖의 것."
    assert salary_notices("", text, 2) == ("WARN:SALARY_HIDDEN:2", "WARN:SALARY_TABLE_LEFT:3")
    assert not tells_of_pay(("WARN:CONVERT_IMAGE:1",)) and tells_of_pay(("WARN:CONVERT_IMAGE:1", "WARN:SALARY_HIDDEN:1"))


def test_a_long_text_takes_time_in_step_with_its_length():
    assert pay_left("", "급여 " * 200_000) == 0 and pay_left("", "| 연봉 | 5200 |\n" * 50_000) == 1 and pay_left("", "일십" * 100_000) == 0
    assert pay_left("", "1," * 200_000) == 0 and pay_left("", "가" * 500_000) == 0
