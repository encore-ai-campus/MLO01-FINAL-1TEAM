"""급여로 보이는 금액의 점수(계획 8.6): 사람이 얼마나 가까운지로 특정 사람의 급여 · 확인 필요 · 아님을 가름. 이름과 사번은 모두 지어낸 것."""
import itertools
import time

import pytest
from test_salary_table import table

from rag_pipeline.document_pii import look
from rag_shared.cleanse import cleanse
from rag_shared.person_names import Staff, people
from rag_shared.policy_settings import DEFAULTS
from rag_shared.salary import pay_scores
from rag_shared.set_apart import closed_up

STAFF = Staff([("홍산", "10234"), ("윤서준", None), ("Nguyen Van An", "A1032"), ("지원한", None), ("서지안", "30418"), ("이용", None), ("목화", None), (None, None), ("가", "1")])
POLICY = DEFAULTS["input_pii_policy"]
FAR = "회사 안내입니다. " * 60
PERSONS, UNSURE, NOT = "특정 사람", "확인 필요", "아님"


def told(text, staff=STAFF, title=""):
    score = max((one.score for part in pay_scores(title, text, people(), staff) for one in part), default=0)
    return PERSONS if score >= POLICY.salary_person_score else UNSURE if score >= POLICY.salary_check_score else NOT


@pytest.mark.parametrize("text", [
    "홍길동 과장의 연봉은 5,200만 원이다.", "인사팀장 연봉은 9,200만 원이다.", "본사 사내변호사(1명)는 연봉이 1억 1,500만 원이다.", "대표이사의 보수는 연 2억 원이다.",  # 한 사람이 맡는 직책
    "성명: 노은재\n연봉: 5,200만 원", "성 명 : 노   은   재\n\n급 여 3 , 4 0 0 , 0 0 0 원", "본인 노은재 (인)\n" + FAR + "\n# 연봉\n연봉 61,000,000원", "# 2026년 연봉\n\n## 재무팀\n\n홍길동 52,000,000원",
    table("이름 | 연봉", "홍산 | 370"), table("성명 | 3월 급여", "홍산 | 350"), "연봉 현황(단위: 백만원)\n\n" + table("이름 | 금액", "홍산 | 52"), "이름,직급,연봉\n홍길동,과장,5200"])
def test_a_persons_pay_is_known_without_the_list_of_staff(text):
    assert told(text, None) == PERSONS


@pytest.mark.parametrize("text", [
    "홍산의 연봉은 오천이백만원이다.", "홍산에게 52,000,000원을 준다. 이는 연봉이다.", "성과급 지급 대상(사번)\n#30418 — 4,100,000원\n#10234 — 3,650,000원", "<tr><td>목화</td><td>연봉</td><td>46,500,000원</td></tr>", "NGUYEN  van an 연봉 52,000,000원",
    "이름,직급,연봉\n홍산,과장,5200"])
def test_the_list_of_staff_tells_a_name_that_does_not_look_like_one(text):
    assert told(text) == PERSONS and told(text, None) != PERSONS


@pytest.mark.parametrize("text", [
    # 급여 낱말은 없고 직원의 이름과 금액
    "서지안은 회사에서 1,036,000원을 받았다.", "NGUYEN  van an 52,000,000원 지급", table("홍산 | 300만 원"), "사번 30418\n4,100,000원",
    # 명부에 없어도: 이름 · 직함 + 연 · 월 + 금액
    "임 주임은 지금 월 350 받고 있는데 이직하면 더 받을 수 있다고 하더라고요.", "박서준 대리 월 420으로 맞춰 주기로 했습니다.", "김 과장은 연 5,800이면 온답니다.", "이수민 씨 매월 삼백오십만 원 나갑니다.",
    # 급여 낱말이 금액과 같은 문장이고, 사람은 문서의 먼 곳에(8.9-2)
    "# 1. 발령 내용\n대상: 서예린\n\n# 2. 보수\n연봉 61,000,000원", "윤서준 님, 입사를 축하합니다.\n" + FAR + "\n연봉은 52,000,000원입니다."])
def test_what_a_person_has_to_look_at(text):
    assert told(text) == UNSURE


@pytest.mark.parametrize("text", [
    "", "급여는 매월 25일에 지급한다.", "제100조에 따라 임금을 지급한다.", "임금의 100%를 지급하고 180일 안에 정산한다.", "급여 규정(IT-HR-007/008)을 본다.", table("성명 | [급여]", "홍길동 | [급여]"),
    # 사람이 없음: 기준표 · 규정 · 구매
    "과장급 연봉은 오천이백만원이다.", "월급은 삼백 오십만 원이다.", table("직급 | 연봉", "과장 | 5,200만 원"), "팀장 연봉 상한은 9,500만원이며, 초과하려면 승인이 필요하다.", "정보보안팀 신입 1명의 연봉을 4,300만 원으로 한다.",
    "직책수당: 파트장 월 20만원, 팀장 월 40만원, 실장 월 70만원", "과장은 월 350만 원을 받는다.", "법률 자문료로 외부 변호사에게 300만 원 이하를 지급한다.", "숙박비는 1박 100,000원이다.",
    # 이름은 있지만 급여가 아님
    "김 과장은 3월 350건을 처리했다.", "박 대리는 월 12회 당직을 선다.", "이 부장이 맡은 매장은 연 5% 성장했다.", "담당: 홍길동 과장\n\n노트북 구매 3,000,000원", "주문 번호 30418 의 대금은 4,100,000원이다.",
    # 직원의 이름과 같은 다른 말
    "이용 금액 300만 원", "최지원한 금액 300만 원", "지원한다면 300만 원"])
def test_what_is_not_a_persons_pay(text):
    assert told(text) == NOT


def test_the_same_name_counts_in_a_cell_or_before_a_title():
    for name in ("이용", "지원한"):
        assert [told(text) for text in (f"{name} 과장 300만 원", table(f"{name} | 300만 원"), f"{name}님께 300만 원")] == [UNSURE] * 3


NAMES = ["옥정수", "박도윤", "김민지", "박지성", "이수한", "최은기", "유다이", "정다은", "Olivia Han"]  # 가운데 다섯은 흔한 끝 글자


# 약속(계획 8.11)의 시험에 섞는 말. 뒤에 오는 말은 코드의 목록과 따로 적음
PEOPLE = ["조현기", "옥정수", "이수한", "최은기", "유다이", "남궁솔아", "Olivia Han", "응우옌 티 란", "H190111", "30418"]
FOLLOWS = ["", "의", "뿐이며", "이라는 직원의", "이야말로", "조차", "마저도", "였고", "더러", "씨가", "·", ", ", "(내선 2231)", " 개발1팀", " 천안공장", " 건설사업부", " 백오피스", "경영지원팀"]
PAYS, SUMS = ["연봉", "월급여", "기본급", "성과급", "퇴직금", "상여", "급여"], ["5,400만 원", "3,870,000원", "5400", "오천이백만 원", "52,000,000"]


def on_the_list(who):
    return Staff([(None, who) if who[-1].isdigit() else (who, None)])


def mixed(shapes, people=PEOPLE, follows=FOLLOWS):
    """모든 사람 × 뒤에 오는 말 × 문장. 급여 낱말과 금액은 돌려 가며."""
    sums = itertools.cycle(itertools.product(PAYS, SUMS))
    return [(who, shape.format(who=who + follow, pay=pay, money=money)) for (shape, who, follow), (pay, money) in zip(itertools.product(shapes, people, follows), sums)]


def test_a_person_on_the_list_in_the_same_sentence_as_pay_is_always_looked_at():
    """약속 가: 뒤에 무슨 말이 붙고 규정의 말 · 이름표가 곁에 있어도."""
    texts = mixed(["{who} {pay} {money}", "{pay} {money} {who}", "{pay}은 {who} {money}", "| {who} | {pay} | {money} |", "담당: {who} {pay} {money}", "작성자: {who}, {pay} {money} 이하 한도", "{who} {pay} 예산 {money} 이내"])
    assert [text for who, text in texts if told(text, on_the_list(who)) == NOT] == []


def test_a_person_on_the_list_near_the_pay_is_always_looked_at():
    """약속 나: 그 사람이 다른 문장에서 무슨 일을 해도."""
    texts = mixed(["{who} 결제 시스템을 담당한다. 현재 {pay}은 {money}이다.", "{who} 작성했다.\n{pay} {money}", "{pay}은 {money}이다. 다음 분기부터 적용한다. {who} 맡는다.", "{who} 승인했다.\n\n{pay} 한도 {money} 이내"])
    assert [text for who, text in texts if told(text, on_the_list(who)) == NOT] == []


def test_the_place_of_the_amount_does_not_move_when_one_name_is_inside_another():
    text = "Olivia Han 상여 300만 원"
    assert [text[one.start:one.end] for one in pay_scores("", text, people(), Staff([("Olivia Han", None), ("Han", None)]))[1]] == ["300만 원"]


@pytest.mark.parametrize("after", ["인상", "조정", "회신 요망", "분할 지급", "개인별 통보", "명시", "자동이체", "점검", "일괄 지급", "건강보험 별도", "차등 지급"])
def test_the_word_after_an_amount_is_not_read_as_a_unit(after):
    who = Staff([("옥정수", None), ("오천", None)])
    assert [told(f"옥정수 연봉 {money} {after}", who) for money in ("5,200", "5200", "5,200만", "2억 1천")] == [PERSONS] * 4
    assert told("오천의 연봉은 오천만 원이다", who) == told("연봉 5400 조현기", Staff([("조현기", None)])) == PERSONS


@pytest.mark.parametrize("count", ["5,200 명", "5,200명", "5,200 명이", "5만 명", "5만명", "5 만 건을", "300 시간", "120 개를"])
def test_a_unit_that_ends_there_is_still_a_unit(count):
    assert told(f"서지안 급여 대상 {count}") == NOT


def test_a_word_that_only_begins_like_a_team_or_a_day_leaves_the_pay():
    assert [told(f"서지안 {pay} 5,200만 원을 돌려받는다") for pay in ("급여 일부", "급여 부족분", "급여 건강보험료")] == [PERSONS] * 3
    assert [told(f"급여{word} 식사 300만 원", Staff([])) for word in ("팀", " 팀에서", " 건")] == [NOT] * 3


@pytest.mark.parametrize("who", ["EMP-1023", "K-330127", "HRXX20231", "2019-1187", "영업-0012", "A.1023", "Trần Văn Nam", "Kil-dong Hong", "O'Neil Kim", "김민지B", "김민지(영업)"])
def test_a_value_on_the_list_is_known_as_it_is_written(who):
    number = who[-1].isdigit()
    staff = Staff([(None, who) if number else (who, None)])
    texts = [f"{who} 연봉 5,200만 원으로 확정", f"{who}의 면담을 했다. 연봉은 5,200만 원이다.", f"| {who} | 연봉 | 5200 |"]
    assert [told(text, staff) for text in texts] == [PERSONS] * 3
    assert told(f"X{who}Z 연봉 5,200만 원", staff) == NOT or not number


def test_a_name_with_spread_letters_is_on_the_list_too():
    text = "옥 정 수  연 봉 5,200만 원"
    assert told(text, Staff([("옥정수", None)])) == PERSONS and told(text, Staff([])) == NOT


def test_a_name_of_two_letters_counts_in_the_same_sentence_as_pay():
    texts = mixed(["{who} {pay} {money}", "{pay} {money} {who}", "{pay}은 {who} {money}", "{who} 월 412만 원을 받는다."], ["강솔", "이한"], ["", "의", "은", "에 대한", "부터", "까지", "으로", "에게만", "입니다"])
    assert [text for who, text in texts if told(text, on_the_list(who)) == NOT] == []
    who = Staff([("유지", None), ("이상", None), ("강솔", None)])
    assert [told(text, who) for text in ("연봉을 유지하고 상여 300만 원을 준다.", "연봉 유지비 300만 원", "3년 이상 근무하면 연봉 300만 원을 올린다.", "이상은 연봉이 5,200만 원이다.", "강솔은 회의실을 맡는다. 상여는 300만 원이다.")] == [NOT] * 5  # 아는 말과 같은 이름은 약속 가의 예외
    assert [told(text, who) for text in ("이상의 연봉은 5,200만 원", "이상 과장 상여 300만 원", table("이상 | 연봉 | 5,200만 원"))] == [PERSONS] * 3


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("shape", [
    "{}의 내년도 연봉은 5,200만 원으로 한다.", "{}에 대한 연봉은 5,200만 원으로 한다.", "{}은 월 412만 원을 받는다.", "{}만 연봉 5,200만 원으로 조정한다.", "{}의 월 평균임금은 4,120,000원이다.",
    "지난달 입사한 {}이 받는 기본급은 월 310만 원이다.", "내년도 연봉은 {}이 5,200만 원, 나머지는 동결이다.", "연봉 5,200만 원을 받는 사람은 {}이다.", "연봉 5,200만 원으로 계약한 사람은 {}입니다.", "{}, 연봉 5,200만 원", "{} 연봉 5,200만 원",
    "성과급 700만 원은 {}에게 지급한다.", "성과급 700만 원은 {}으로 확정한다.", "마케팅팀 {}부터 연봉 5,200만 원을 적용한다.", "{}의 경우 연봉이 5,200만 원이다.", "인사팀은 {}까지 연봉 5,200만 원으로 맞춘다."])
def test_a_name_on_the_list_is_known_whatever_follows_it(name, shape):
    """명부에 있는 직원의 급여가 조사 하나 때문에 검수 없이 게시되지 않음."""
    assert told(shape.format(name), Staff([(name, None)])) != NOT


def test_a_part_of_another_word_is_not_a_name():
    who = Staff([("이지원", None), ("Han", None), ("박지성", None)])
    assert [told(text, who) for text in ("이지원금 300만 원을 준다.", "Handle 연봉 5,200만 원", "Olivia Han 연봉 5,200만 원", "신박지성향 조사 상여 300만 원")] == [NOT, NOT, PERSONS, NOT]


@pytest.mark.parametrize("text", ["H190111의 연봉은 5,200만 원이다.", "사원H190111 연봉 5,200만 원", "h190111은 월 5,200만 원", "| H190111 | 연봉 | 5,200만 원 |"])
def test_a_staff_number_may_be_followed_by_a_particle(text):
    assert told(text, Staff([(None, "H190111")])) in (PERSONS, UNSURE)


def test_a_staff_number_is_not_an_amount():
    text = "성과급 지급 대상(사번)\n#30418 — 4,100,000원\nA1032 3300000 연봉\n상여는 30418원, 1,030,418원"
    assert [text[one.start:one.end] for one in pay_scores("", text, people(), STAFF)[1]] == ["4,100,000원", "3300000", "30418원", "1,030,418원"]
    assert told("옥정수 연봉 5200", Staff([("옥정수", None), (None, "5200")])) == PERSONS  # 바로 앞이 급여 낱말이면 다른 직원의 사번과 같아도 금액


CONTACT = ["담당: 인사팀 서지안(내선 2231)", "문의는 서지안 대리에게 한다.", "작성: 서지안 / 검토: 홍산 / 승인: 대표이사", "기안자: 서지안", "| 담당 | 서지안 |", "담당: 인사팀 급여 담당 서지안"]


@pytest.mark.parametrize("contact", CONTACT)
@pytest.mark.parametrize("text", [
    table("직급 | 연봉", "과장 | 5,200만 원"), "신입사원 초임은 연봉 4,000만 원으로 한다.", "상여금은 설과 추석에 30만 원씩 지급한다.", "식대는 월 20만 원이다.", "기본급은 월 2,300,000원으로 한다.", "하계 휴가비 300,000원을 준다."])
def test_a_person_to_ask_does_not_own_the_amounts_of_a_rule(text, contact):
    for whole in (f"{text}\n\n{contact}\n", f"{contact}\n\n{text}\n"):
        assert told(whole) == told(whole, None) == NOT


def test_a_name_with_pay_right_after_it_is_the_owner_even_behind_a_label():
    amount = "\n급여 5,200만 원"
    assert [told(text + amount) for text in ("문의는 총무팀으로 하고 서지안 처우는 아래와 같다.", "검토: 서지안 연봉 인상안", "검토: 30418의 연봉 인상안")] == [PERSONS] * 3
    assert told("검토: 인사팀 급여 담당 서지안" + amount) == NOT


def test_a_person_to_ask_does_not_hide_the_owner():
    assert told("담당: 인사팀 서지안\n\n홍길동 과장 연봉 5,200만 원") == PERSONS and told("담당자 서지안 대리의 연봉은 5,200만 원이다.") == PERSONS
    assert told("감우석 대리의 자리는 3층이다. 문의는 감우석 대리에게 한다.\n수당 5만 원", None) == UNSURE
    assert told("요청자: 서지안\n11월 실수령액 2,640,000원") == PERSONS  # 요청 · 신청한 사람은 그 급여의 주인일 수 있음


@pytest.mark.parametrize("text, want", [
    *((table("직책 | 월 수당", f"{role} | 100만 원", "팀장 | 30만 원"), NOT) for role in ("공장장", "지점장", "대표이사", "법인장", "인사팀장")),
    ("| 구분 | 수당 |\n| 지점장 | 60만 원 |", NOT), ("공장장 연봉은 1억 원이다.", PERSONS), ("감사의 연봉은 5,000만 원이다.", PERSONS), ("상근감사 보수는 월 900만 원이다.", PERSONS), ("감사 자료 수집 수당 5만 원", NOT),
    ("자격수당은 노무사 자격을 가진 직원에게 월 30만 원을 지급한다.", NOT), ("상여금은 대표이사의 결정에 따라 1인당 100만 원을 지급할 수 있다.", NOT), ("특별상여는 대표이사가 정하며 100만 원으로 한다.", NOT)])
def test_a_post_is_a_person_in_a_sentence_and_not_in_a_scale(text, want):
    assert told(text, None) == want


@pytest.mark.parametrize("text", [
    "2027년도 이사 보수는 총액 15억 원으로 한다.", "연 30만 원까지 지원하며 팀장이 승인하는 수당", "수당 50만 원을 지급하고 팀장이 확인한다.", "수당 20만 원을 지급하되 팀장이 확인한다.", "수당이 50만 원을 초과하면 본부장이 본다.",
    "성과급 재원은 18억 원이며 4월 이사회에서 정한다."])
def test_words_of_a_rule_before_a_title_are_not_a_name(text):
    assert told(text, None) == NOT


def test_a_word_before_a_title_that_is_not_like_a_name_may_be_one():
    """드문 성씨. `특정 사람` 은 아니고 사람이 봄."""
    assert [told(text) for text in ("경태현 전무 퇴직위로금 2억 원", "옹 실장은 작년에 상여만 2천만 원", "필요한 경우 팀장이 야간수당 5만 원을 신청한다.", "수당 한도는 사원 월 50만 원입니다.")] == [UNSURE] * 3 + [NOT]
    assert told("경태현 전무 연봉 2억 원", None) == told("온유하 사원의 급여는 월 225만 원", None) == PERSONS  # 견줄 명부가 없는 곳: 저절로 가림
    assert told("남궁 과장 연봉 5,200만 원", None) == PERSONS


@pytest.mark.parametrize("pay", ["급여", "연봉", "월급", "기본급", "상여", "임금", "성과급", "인센티브", "퇴직금", "봉급"])
def test_a_grade_is_not_a_person_and_the_pay_after_a_title_is_not_a_grade(pay):
    """`팀장급` 의 급과 `팀장 급여` 의 급."""
    owners = [f"인사팀장 {pay} 월 800만 원", f"인사팀장{pay} 월 800만 원", f"김민지 과장{pay} 월 800만 원", f"김민지 과장 {pay} 월 800만 원"]
    assert [told(text, None) for text in owners] == [PERSONS] * 4 and told(f"이상 과장{pay} 월 800만 원", Staff([("이상", None)])) == PERSONS
    grades = [f"{grade} {pay} 월 800만 원" for grade in ("팀장급", "인사팀장급", "인사팀장 급", "인사팀장 이상", "과장급 이상", "영업 과장급 이상", "신입 과장급")]
    assert [told(text, None) for text in grades] == [NOT] * 7 and told(f"이상 과장급 {pay} 월 800만 원", Staff([("이상", None)])) == NOT


@pytest.mark.parametrize("words", ["노트북 구매", "예산", "최대"])
def test_an_amount_of_business_beside_an_employee_is_not_pay(words):
    assert told(f"서지안 {words} 300,000원") == NOT and told("서지안 300,000원") == UNSURE


@pytest.mark.parametrize("text, want", [
    ("이수민 과장은 5,200만 원에 받기로 했다.", UNSURE), ("이수민 과장 재계약 5,200만 원", UNSURE), ("이수민 과장 회의실 5,200만 원", NOT),  # 급여일 수도 있는 말
    ("이수민 과장은 월 120만 원이 든다고 했다.", UNSURE),  # 급여 낱말이 가까이 없음
    ("보상 규정\n제9조(처우 통보) 신입의 연봉은 4,000만 원이다.", NOT),
    ("연봉 통지\n\n5,200만 원", UNSURE), ("근로계약서\n\n임금 월 310만 원", UNSURE), ("안내문\n\n임금 월 310만 원", NOT),  # 한 사람에게 주는 문서
    (table("이름 | 홍산", "직급 | 과장", "연봉 | 5,200만 원"), PERSONS), (table("항목 | 홍산", "직급 | 과장", "연봉 | 5,200만 원"), NOT), (table("이름 | 연봉", "Maria Santos | 5200"), PERSONS), (table("이름 | 연봉", "L1 | 5200"), NOT),
    ("성명: 바트바야르\n월급 310만 원", UNSURE), ("name=Priya\nsalary 5,200만 원", UNSURE), ("Priya\nsalary 5,200만 원", NOT), ("빙하늘 귀하\n\n연봉은 5,200만 원입니다.", UNSURE),
    (table("1 | 홍길동 과장 9,000만원, 연봉"), PERSONS), ("저는 연봉이 5200인데 동결입니다. 홍길동 과장 드림", UNSURE), ("홍길동 과장 연봉이 5,700인 점을 본다.", PERSONS), ("홍길동 과장 임금 설명회에 300인이 왔다.", NOT)])
def test_each_hint_counts(text, want):
    assert told(text, None) == want


def test_the_title_counts_too():
    assert pay_scores("홍산 연봉 5200만원 통지", "본문", people(), STAFF)[0][0][:2] == (6, 12)
    assert told(table("성명 | 3월", "홍산 | 350"), title="2026년 3월 급여대장") == PERSONS and told("4월 10일 입금 1,036,000원", title="서지안 정산 내역") == UNSURE
    assert told("매월 25일에 준다.", title="급여 규정") == NOT


def test_an_amount_with_no_word_of_pay_near_is_not_surely_pay():
    assert told("서지안: 서버를 한 대 더 사면 월 120만 원이 든다고 합니다.") == UNSURE


def test_a_heading_ends_what_is_near():
    text = "홍길동 과장이 맡는다.\n\n{}연봉은 5,200만 원이다."
    assert told(text.format(""), None) == UNSURE and told(text.format("## 제2조\n\n"), None) == NOT


def test_the_words_of_a_rule_beside_the_amount_lower_it():
    assert told("홍길동 과장의 상여 한도는 300만 원이다.", None) == UNSURE and told("홍길동 과장의 상여는 300만 원이다.", None) == PERSONS


@pytest.mark.parametrize("text", ["허준 님 월 급여 3,290,000원", "월 급여는 허준 님 몫으로 3 , 2 9 0 , 0 0 0 원"])
def test_a_line_is_read_as_written_and_closed_up(text):
    """붙인 글만 보면 이름이 `님월` 에 묻히고, 적힌 글만 보면 벌어진 금액이 안 보임."""
    assert told(text, None) == PERSONS


def test_only_single_letters_are_closed_up():
    assert closed_up("기 본 급  3 , 4 0 0") == "기본급3,400" and closed_up("| 성 명 | 홍길동 |") == "|성명| 홍길동 |"
    assert closed_up("월 급여는 25일에 준다") == "월 급여는 25일에 준다"


@pytest.mark.parametrize("text", [
    "연봉\n단위" + " " * 4_000 + "x", "근로자" + " " * 40_000 + "x 300만 원", "성명" + "_" * 40_000 + "x 300만 원", "이름" + "*" * 40_000 + "x 300만 원",  # 되짚던 두 꼴
    "\n".join("#" * i + " 가" for i in range(1, 600)) + "\n연봉 300만", "#" * 100_000 + " 연봉 300만", "연봉 1만 " + "1 " * 60_000, "연봉 " + "1만 " * 60_000, "1," * 30_000 + "연봉 1만 원",
    "급여 " * 60_000, "| 연봉 | 5200 |\n" * 20_000, "일십" * 60_000, "1," * 60_000, "1." * 60_000, "가" * 100_000, "가 " * 60_000, "기" + " " * 60_000 + "본"])
def test_repeated_letters_do_not_hold_the_worker(text):
    """한 줄로 워커를 세우지 못함."""
    started = time.process_time()
    look({"title": text}, cleanse(text), POLICY, STAFF)
    assert time.process_time() - started < 6


def test_the_time_does_not_grow_with_the_number_of_staff():
    """직원 5,000명. 금액마다 명부를 훑으면 5,000 × 1,000."""
    given = [a + b + c for a in "지민재준서다수하정태" for b in "예성우동현진은규연영" for c in "채찬혜윤결빈훈"]
    names = [surname + name for surname in "김이박최정강조윤" for name in given][:5_000]
    text = table("성명 | 연봉", *(f"{name} | 52,000,000원" for name in names[::5]))
    took = []
    for staff in (Staff([]), Staff([(name, str(20_000 + i)) for i, name in enumerate(names)])):
        started = time.process_time()
        assert len(look({}, text, POLICY, staff).body) == 1_000
        took.append(time.process_time() - started)
    assert took[1] < took[0] + 0.5


def test_many_people_with_the_same_first_word_take_no_longer():
    names = [f"응우옌 {a} {b}" for a in "반티득꽝민탄안훙남롱빈란링타오바" for b in "가나다라마바사아자차카타파하거너더러머버서어저처커터퍼허고노"][:450]
    text = table("성명 | 월급여", *(f"{name} | 2,300,000" for name in names))
    started = time.process_time()
    assert len(look({}, text, POLICY, Staff([(name, None) for name in names])).body) == 450
    assert time.process_time() - started < 2


def test_repeated_spaced_staff_number_is_matched_every_time():
    text = "E 1 2 3 4 5\n" + "가" * 400 + "\nE 1 2 3 4 5\n연봉 5,200만원"
    assert told(text, Staff([("김철수", "E12345")])) == PERSONS
