"""특정 사람의 것으로 찾지 못했어도 급여로 보이는 금액이 있는지와 그 자리(하나라도 있으면 사람이 본 뒤에 게시). 이름은 지어낸 것."""
import time

import pytest

from rag_shared.cleanse import cleanse, mask_pii
from rag_shared.policy_settings import DEFAULTS
from rag_shared import salary_left
from rag_shared.salary_left import pay_left
from rag_shared.salary_words import closed_up
from rag_shared.source_header import header_pii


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
    left = pay_left("", text)
    assert left.count == 1 and all(text[start:end].strip() for start, end in left.sections[0]) and left.sections[0]


@pytest.mark.parametrize("text", [
    "", "급여는 매월 25일에 지급한다.", "2026년 3월 급여일은 25일이다.", "제100조에 따라 임금을 지급한다.", "급여 규정(IT-HR-007/008)을 본다.", "임금의 100%를 지급하고 180일 안에 정산한다.",
    "급여 문의는 인사팀에 한다.\n\n## 제2조\n\n숙박비는 1박 100,000원이다.", table("숙소 | 한도", "호텔 | 300,000원"), "기획 실장은 500만 원까지 전결한다.", "유지보수 비용은 3,000,000원이다.", "지급여부는 3,000,000원을 넘는지로 정한다.",
    table("구분 | 급여 제도", "도입 | 2026"), "단위는 천원이다. 급여는 따로 정한다.", table("성명 | [급여]", "홍길동 | [급여]")])
def test_what_is_not_pay_is_published_as_before(text):
    assert pay_left("", text).count == 0


def test_the_title_counts_too():
    title = "홍산 연봉 5200만원 통지"
    left = pay_left(title, "본문")
    assert [title[start:end] for start, end in left.title] == ["5200만원"] and left.count == 1 and left.sections == []
    assert pay_left("2026년 3월 급여대장", table("성명 | 3월", "홍산 | 350")).count == 1 and pay_left("급여 규정", "매월 25일에 준다.").count == 0


def test_the_places_are_counted_by_section():
    text = "\n\n".join(f"## 제{n}조 (임금)\n\n시급은 {n}2,000원이다." for n in range(1, 4)) + "\n\n## 제4조\n\n그 밖의 것."
    assert [[text[start:end] for start, end in section] for section in pay_left("", text).sections] == [["12,000원"], ["22,000원"], ["32,000원"]]
    assert pay_left("", "####### 가\n연봉 5200\n####### 나\n연봉 4100").count == 1  # 일곱 개부터는 제목이 아님


def test_a_section_without_a_clear_amount_is_pointed_at_by_its_first_line_with_words(monkeypatch):
    """줄바꿈 없는 빈칸만 든 제목 줄은 자리가 0글자라 표에 넣지 못함."""
    monkeypatch.setattr(salary_left, "_amounts", lambda lines: [])
    text = "# \u00a0\n\n연봉 5,200만 원\n"
    [[(start, end)]] = pay_left("", text).sections
    assert text[start:end] == "연봉 5,200만 원"


@pytest.mark.parametrize("title, text", [
    ("조정 안내", "도하윤 님께\n\n4월부터 아래와 같이 바뀝니다.\n\n월 430만 원으로 조정"), ("정산", "노은재 (3/31 퇴사)\n7일 × 148,000원 = 1,036,000원"), ("증명서", "성명 노은재\n\n부서 재무팀\n\n연간 57,000,000원"),
    ("답변서", "진정인 서지안은 2025. 3. 4. 입사하여 회사의 재무팀에서 일하면서 매달 거르지 않고 정해진 날에 월 2,850,000원을 받았으며 그 밖의 다툼은 없다."),
    ("정산 내역", "## 대상\n\n서지안\n\n## 금액\n\n1,036,000원"), ("서지안 정산 내역", "4월 10일 입금 1,036,000원"), ("1,036,000원 입금", "서지안"), ("명단", table("성명 | 부서", "이산 | 재무팀") + "\n\n## 금액\n\n1,036,000원")])
def test_a_name_and_an_amount_anywhere_in_one_document(title, text):
    assert pay_left(title, text).count == 1


def test_an_amount_without_a_name_or_a_name_without_an_amount():
    assert pay_left("여비 규정", "숙박비는 1박 100,000원이다.\n\n## 제2조\n\n담당은 재무팀이다.").count == 0 == pay_left("담당 안내", "홍길동 과장이 맡는다.\n\n365일 연다.").count
    # 긴 글에서 이름처럼 읽히는 말(`마진율`)은 이름이 아님
    assert pay_left("", "거래를 새로 맺을 때는 담당 부서가 마진율 목표와 재고 회전과 반품 비율을 함께 살펴 조건을 정하고 그 까닭을 문서로 남겨 다음 거래에서 다시 볼 수 있게 하며 금액이 1,000만 원을 넘으면 합의를 받는다").count == 0


@pytest.mark.parametrize("text", ["기 본 급  3 , 4 0 0 , 0 0 0", "퇴 직 금 : 32,949,000원", table("성 명 | 홍 산", "실 지 급 액 | 3,312,000"), "# 급 여\n\n이 산   3,400,000", "성\u00a0 명 : 노   은   재\n\n3,400,000원"])
def test_letters_set_apart_in_a_form_are_read_together(text):
    assert pay_left("", text).count == 1


@pytest.mark.parametrize("text", ["허준 님 월 3,290,000원", "월 급여는 허준 님 몫으로 3 , 2 9 0 , 0 0 0 원", "## 허준 님 월\n\n3,290,000원"])
def test_a_line_is_read_as_written_and_closed_up(text):
    """붙인 글만 보면 이름이 `님월` 에 묻히고, 적힌 글만 보면 벌어진 금액이 안 보임."""
    assert pay_left("", text).count == 1


def test_only_single_letters_are_closed_up():
    assert closed_up("기 본 급  3 , 4 0 0") == "기본급3,400" and closed_up("| 성 명 | 홍길동 |") == "|성명| 홍길동 |"
    assert closed_up("월 급여는 25일에 준다") == "월 급여는 25일에 준다"


@pytest.mark.parametrize("text", [
    "연봉\n단위" + " " * 4_000 + "x", "근로자" + " " * 40_000 + "x 300만 원", "성명" + "_" * 40_000 + "x 300만 원", "이름" + "*" * 40_000 + "x 300만 원",  # 되짚던 두 꼴
    "\n".join("#" * i + " 가" for i in range(1, 600)) + "\n연봉 300만", "#" * 100_000 + " 연봉 300만",  # 깊은 제목
    "급여 " * 60_000, "| 연봉 | 5200 |\n" * 20_000, "일십" * 60_000, "1," * 60_000, "1." * 60_000, "가" * 100_000, "가 " * 60_000, "기" + " " * 60_000 + "본"])
def test_repeated_letters_do_not_hold_the_worker(text):
    """한 줄로 워커를 세우지 못함. 바르면 0.3초 안이고, 되짚으면 수십 초."""
    started = time.perf_counter()
    masked = mask_pii(cleanse(text))[0]
    pay_left("", masked)
    pay_left(text, "")
    header_pii({"title": text}, DEFAULTS["input_pii_policy"])
    assert time.perf_counter() - started < 5
