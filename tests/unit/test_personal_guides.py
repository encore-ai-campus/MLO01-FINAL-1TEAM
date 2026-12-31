"""개인 · 실시간 물음의 안내(협업안내 v2.4 3.1절의 여섯 범주). 문구는 원문 표 그대로이고, 규정을 묻는 물음에는 붙지 않음."""
import re
import signal
import time

import pytest
import yaml
from fakes import QA_SETTINGS, FakeLLM
from test_qa import ANSWERABLE, STEPS, FakeEngine, ask, chunk, dictionary, enough, result, stats  # noqa: F401
from test_qa import QA_DEPTS, RULES

from rag_api.qa import service
from rag_api.rules import values
from rag_shared.policy_settings import DEFAULTS
from rag_shared.tokenize import ConceptTerm, load_dictionary, tokenize_ko

GUIDES = DEFAULTS["answer_texts"].personal_guides

LEAVE = "개인별 잔여 연차 및 휴가 사용 내역은 사내 그룹웨어 [근태/휴가] 메뉴에서 확인해 주세요."
PAY = "개인별 급여 및 급여명세서는 사내 그룹웨어 [급여명세서] 메뉴에서 확인해 주세요."
TAX = "개인별 연말정산 환급액 및 정산 내역은 사내 그룹웨어 [급여/연말정산] 메뉴에서 확인해 주세요."
EXPENSE = "개인별 법인카드 사용·미정산 및 출장비 정산 내역은 [재무 정산 시스템]에서 확인해 주세요."
APPROVAL = "기안하신 문서의 결재 진행 상태는 사내 그룹웨어 [전자결재] 메뉴에서 확인해 주세요."
CS = "개별 고객 문의 및 환불 건 처리 현황은 [CS/상담 관리 시스템]에서 확인해 주세요."

PERSONAL = {
    LEAVE: ["남은 연차 며칠이야?", "내 남은 연차 며칠이야?", "잔여 휴가 알려줘", "반차 사용 일수 알려줘", "병가 사용 일수", "올해 연차 며칠 썼어?",
            "연차 몇 개 남았는지 알려줘", "우리 팀 팀장님이 다음 달 초에 휴가를 내셨는지 알려 줘."],
    PAY: ["이번 달 실수령액 얼마야?", "실수령액 알려줘", "급여명세서 보여줘", "급여 명세서 보여줘", "이번 달 급여명세서", "내 월급 얼마야?", "이번 달 급여 공제 내역 보여줘"],
    TAX: ["올해 연말정산 환급액 얼마 나와?", "연말정산 환급액은 얼마인가요?", "연말정산 공제 내역 보여줘", "올해 연말정산 환급액", "세액공제 내역 알려줘", "세액 공제 내역",
          "연말정산 소득공제 내역 조회해 줘"],
    EXPENSE: ["미정산 전표 있어?", "미정산 전표 몇 건 있나요?", "법인카드 사용액 얼마야?", "이번 달 법인카드 얼마 썼어?", "출장비 정산 됐어?",
              "출장비 정산 다 됐나요?", "출장비 정산 내역 조회해 줘", "지난주 신청한 출장비 정산 건 처리 상태"],
    APPROVAL: ["휴가 신청 승인됐어?", "휴가 신청 승인 현황 알려줘", "전자결재 진행 현황", "전자결재 진행 상태 확인해 줘", "내가 올린 기안 결재 어디까지 됐어?",
               "제가 올린 지출결의서 진행 현황은?", "신청한 휴가 건 처리 상태 알려줘"],
    CS: ["어제 접수된 고객 환불 처리 상태", "어제 접수된 고객 환불 건 처리 상태가 어떻게 돼?", "고객 문의 처리 현황 알려줘", "CS 처리 상태 알려줘",
         "B씨 환불 건 처리 상태 알려줘"],
}
# 같은 낱말로 규정 · 절차 · 기준을 묻는 물음
REGULATION = ["출장비 정산 기한은?", "연차 이월 규정은?", "남은 연차는 다음 해로 이월되나요?", "남은 휴가 일수 보상은?", "남은 연차 확인 방법은?",
              "잔여 연차 수당은 어떻게 계산하나요?", "병가는 며칠까지 쓸 수 있나요?", "연차는 며칠 전에 신청해야 하나요?", "반차 신청은 어디서 하나요?",
              "급여명세서는 언제 나오나요?", "급여 지급일은 언제인가요?", "연봉 협상 절차는?",
              "연말정산 환급액은 언제 지급되나요?", "연말정산 공제 항목은?", "연말정산 제출 서류는?", "의료비 세액공제 한도는 얼마인가요?",
              "법인카드 사용 한도는 얼마인가요?", "법인카드 사용액 정산 기한은?", "미정산 전표 처리 절차는?", "미정산 전표가 있으면 어떻게 되나요?",
              "출장비는 얼마까지 지원되나요?", "출장비 정산에 필요한 서류는?", "법인카드 분실하면 어떻게 하나요?",
              "휴가 신청 승인은 누가 하나요?", "전자결재 결재선 기준은?", "결재가 반려되면 어떻게 하나요?", "전결 규정이 개정됐나요?",
              "환불 규정은?", "환불 기준이 바뀌었나요?", "고객 환불 처리 기한은 며칠인가요?", "환불 절차가 어떻게 되나요?",
              # 물음 꼴이 비슷해 개인 물음으로 잘못 읽기 쉬운 것
              "퇴직금 공제 내역", "급여 공제 내역은", "공제 내역은?", "법인카드 사용 금액은 얼마인가요?", "월급은 며칠인가요?", "환불 처리 상태표",
              "문의 처리 상태 코드", "휴가 승인 났으면", "연차 며칠 썼으면", "연차 며칠 썼을 때 소멸돼?", "법인카드 얼마 썼을 때 보고해?", "결재 승인 상태값",
              "CS 처리 현황 보고서", "환불 처리 상태별 기준", "기안 승인 났을 때"]


def notices(question):
    """근거가 없을 때의 안내. 개인 · 실시간 물음의 안내는 근거 부족 응답에만 붙음."""
    return [n.text for n in ask(FakeEngine(result([])), question=question).notices if n.kind == "personal_data_guide"]


@pytest.mark.parametrize("guide, question", [(guide, question) for guide, questions in PERSONAL.items() for question in questions])
def test_each_of_the_six_kinds_gets_its_own_menu(guide, question):
    assert notices(question) == [guide]


@pytest.mark.parametrize("question", [*REGULATION, *ANSWERABLE, *STEPS])
def test_a_question_about_the_rules_gets_no_personal_guide(question):
    assert notices(question) == []


@pytest.mark.parametrize("question", REGULATION)
def test_a_question_about_the_rules_is_searched_and_answered(enough, question):  # noqa: F811
    engine, llm = FakeEngine(result([chunk("A")])), FakeLLM()
    assert ask(engine, llm=llm, question=question).result == "answered" and len(engine.queries) == len(llm.calls) == 1



# 특정 건의 처리 현황: 규정 문서에 답이 없어 검색 · AI 없이 안내(QA 기준서 3.1 ④, 협업안내 v2.4 3.1절)
STATUS = {
    LEAVE: ["휴가 현황", "연차 상태 알려줘"],  # 신청 · 승인을 묻지 않으면 결재가 아니라 근태
    EXPENSE: ["출장비 정산 됐어?", "출장비 정산 다 됐나요?", "출장비 정산 현황 알려줘", "해외출장비 정산 됐어?"],
    APPROVAL: ["휴가 신청 승인됐어?", "휴가 신청 현황", "전자결재 진행 현황 알려줘", "전자결재 진행 현황", "결재 어디까지 됐어?", "휴가 승인 났는지 확인해 주세요",
               "품의서 결재 아직 어디까지 갔나요?", "지출결의서 처리 상태가 어떻게 되나요?",
               "구매품의서 승인됐어?", "구매 품의 승인됐어?", "지출품의 결재 됐나요?", "오전반차 승인됐어?", "특별휴가 신청 승인 났나요?", "연차휴가 승인됐어?",
               "수정기안 결재 상태 알려줘", "내부결재 진행 상황"],
    CS: ["어제 접수된 고객 환불 건 처리 상태 알려줘", "CS 처리 상태 알려줘", "환불 처리 됐나요?", "고객 문의 처리 현황 알려줘",
         "고객문의 처리 상태", "1:1문의 처리 상태", "취소환불 처리 됐나요?", "문의 처리 상태 알려줘", "문의 처리 됐나요?",
         "상담문의 처리 현황", "문의 건 진행 상황 확인해 주세요"],
}
# 처리 현황의 낱말이 들었지만 방법 · 절차 · 기준 · 규정 · 계산 · 담당을 묻거나, 다음에 할 일을 묻는 물음: 막으면 있는 답을 못 받음
NOT_STATUS = [
    "전자결재 진행 현황은 어떤 순서로 바뀌나요?", "휴가 신청 승인 기준은?", "제 남은 연차 수당은 어떻게 계산하나요?",
    "결재 진행 상태는 어디서 확인하나요?", "결재 진행 상태 확인 방법 알려줘", "전자결재 진행 상태의 종류는?", "전자결재 상태값 의미 알려줘",
    "휴가 신청 승인 절차 알려줘", "휴가 신청 승인은 며칠 걸리나요?", "휴가 승인 현황은 누가 관리하나요?", "휴가 신청이 승인됐을 때 취소할 수 있나요?",
    "휴가 승인됐는데 취소하려면 어떻게 해?", "결재가 반려됐어요", "결재가 반려됐는데 어떻게 하나요?", "결재가 끝났으면 다음 절차는?", "결재 승인 권한은 누구에게 있나요?",
    "품의서 결재 규정 알려줘", "기안 진행 상황 보고 기준은?", "지출결의서 처리 기한은?", "지출결의서 승인 한도는 얼마인가요?",
    "출장비 정산 방법 알려줘", "출장비 정산 처리 절차가 어떻게 되나요?", "출장비 정산이 안 됐을 때 불이익이 있나요?", "출장비 정산은 언제까지 해야 하나요?",
    "출장비 정산 현황 보고는 매월 하나요?", "환불 처리 기준 알려줘", "환불 처리 절차가 어떻게 되나요?", "환불 처리 상태는 어떤 단계로 나뉘나요?",
    "환불 처리됐다고 고객에게 언제 알려야 하나요?", "환불 규정이 개정됐나요?", "교환 신청 기간이 끝났으면 어떻게 하나요?", "CS 처리 상태별 응대 기준은?",
    "CS 처리 현황 보고 주기는?", "고객 문의 처리 상태 표기 규칙 알려줘", "티켓 처리 상태를 바꾸는 방법은?", "문의 접수 뒤 처리 상황을 공유하는 절차는?",
    # 규칙의 낱말이 더 긴 말의 꼬리이거나 다른 뜻인 것(자료에 나온 꼴)
    "반품할 수 있는 제품의 상태는?", "폐기 대상 물품의 상태는 어떻게 되나요?", "취소할 수 있는 주문의 상태는?", "공문의 처리 현황", "DCS 상태는?",
    "입사 2연차 됐나요?", "2연차 현황", "물품의 상태는?", "상품의 상태 알려줘", "구매품의 상태는?", "계약서 본문의 상태", "사업부문의 현황 알려줘",
    "법률고문의 승인 났나요?", "NCS 처리 현황", "화물 운반차 상태는?", "일반차 현황 알려줘", "분할합병가 승인 났나요?",
    "수평연결재 처리 상태는?", "초기안 승인됐나요?", "선수금 반환불 처리 상태는?", "에티켓 상태는?", "공연티켓 현황 알려줘", "티켓 처리 상태 알려줘", "부품 교환 처리 현황은?",
    "주식교환 승인됐나요?", "정보 교환 현황 알려줘", "교환 신청 처리 상태 알려줘",
    # 개인 수치는 앞에서 막지 않음(협업안내 3.1절 "추후 판별 방식 보완 예정")
    "남은 연차 며칠이야?", "이번 달 실수령액 얼마야?", "올해 연말정산 환급액 얼마 나와?", "미정산 전표 있어?", "법인카드 얼마 썼어?"]


@pytest.mark.parametrize("guide, question", [(guide, question) for guide, questions in STATUS.items() for question in questions])
def test_the_status_of_a_case_is_guided_without_searching_or_asking_the_llm(enough, guide, question):  # noqa: F811
    engine, llm = FakeEngine(result([chunk("A")])), FakeLLM()
    r = ask(engine, llm=llm, question=question)
    assert (r.result, engine.queries, llm.calls) == ("insufficient_evidence", [], [])
    assert [(n.kind, n.text) for n in r.notices] == [("personal_data_guide", guide)]


@pytest.mark.parametrize("question", NOT_STATUS)
def test_words_about_status_do_not_block_a_question_the_rules_can_answer(enough, question):  # noqa: F811
    engine, llm = FakeEngine(result([chunk("A")])), FakeLLM()
    assert ask(engine, llm=llm, question=question).result == "answered" and len(engine.queries) == len(llm.calls) == 1


@pytest.mark.parametrize("question", [
    "오늘 들어온 물품의 재고는?", "이번 달 NCS 교육 일정은?", "이번 달 CSAP 심사 일정은?", "이번 주 교통안전표지 점검은 언제야?", "이번 달 연결재무제표 공시일은?",
    "이번 달 전기안전 점검일은?", "이번 달 전기 공급여부는?", "이번 주 화물운반차 운행 시간은?", "오늘 공연 에티켓 교육은 몇 시야?",
    "이번 달 분할합병가 공시일은?", "오늘 주문의 배송 시간은?", "이번 주 공문의 발송일은?", "이번 달 법률고문의 방문일은?"])
def test_a_longer_word_does_not_send_the_asker_to_a_wrong_menu(question):
    """규칙의 낱말을 품은 다른 말. 실시간 물음이라 안내는 붙지만 어느 메뉴인지 모르므로 기본 문구."""
    assert notices(question) == [GUIDES.default]


@pytest.mark.parametrize("question", ["교환 신청 처리 상태 알려줘", "주식 교환 신청 현황", "제품 교환 승인됐나요?", "티켓 처리 상태 알려줘",
                                      "공연티켓 현황 알려줘"])
def test_a_word_with_many_meanings_is_searched_first_and_guided_only_without_evidence(question):
    """교환은 고객의 교환 건일 수도 주식 · 부품 교환일 수도, 티켓은 문의 티켓일 수도 공연 티켓일 수도 있어 앞에서 막지 않음."""
    engine = FakeEngine(result([]))
    r = ask(engine, question=question)
    assert len(engine.queries) == 1 and [n.text for n in r.notices] == [CS]


def test_terms_of_the_company_dictionary_do_not_hide_the_words():
    """회사가 용어로 넣은 `전자결재` 는 검색에서는 한 낱말이지만, 여기서는 그 안의 `결재` 를 봄. 용어를 더해도 안내가 사라지지 않음."""
    asked = {"전자결재 진행 현황": APPROVAL, "난임치료휴가 신청 승인됐어?": APPROVAL, "해외출장비 정산 됐어?": EXPENSE, "품의서 결재 됐나요?": APPROVAL}
    try:
        load_dictionary([ConceptTerm(t) for t in ("전자결재", "난임치료휴가", "해외출장비", "품의서", "구매품의")], "company")
        assert tokenize_ko("전자결재 진행")[0] == "전자결재"  # 용어가 들어간 사전에서 봄
        got = {q: service.analyze(q, RULES, {}) for q in (*asked, "구매품의 상태는?")}
    finally:
        load_dictionary([], "v1.0")
    assert {q: getattr(GUIDES, got[q].guide) for q in asked} == asked and all(got[q].case_status for q in asked)
    assert not got["구매품의 상태는?"].case_status  # 구매품 + 의 로도 읽힘


def test_a_company_adds_one_word_to_the_list(tmp_path):
    data = yaml.safe_load(values.DEFAULT_PATH.read_text(encoding="utf-8"))
    question = "비품 신청 승인됐어?"
    assert not service.analyze(question, RULES, {}).case_status
    data["case_status"]["things"].append("비품")
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    rules = values.load(path)
    assert service.analyze(question, rules, {}).case_status and not service.analyze("비품함 신청 승인됐어?", rules, {}).case_status


WORDS = sorted({word for line in values.DEFAULT_PATH.read_text(encoding="utf-8").splitlines() if not line.strip().startswith("#")
                for word in re.findall("[가-힣A-Za-z]+", line.replace("\\s", " ").replace("\\S", " "))})
FULL = QA_SETTINGS.max_question_chars  # 500


def filled(unit, tail):
    return (unit * FULL)[:FULL - len(tail)] + tail


def rule_time(question):
    """한 물음을 규칙과 안내에 모두 견주는 시간(CPU). 다른 일이 바쁜 컴퓨터에서도 같게."""
    started = time.process_time()
    service.analyze(question, RULES, QA_DEPTS.name_parts)
    return time.process_time() - started


@pytest.fixture
def stuck():
    """되짚기가 끝나지 않는 규칙이 들어와도 시험이 멈추지 않고 실패하게."""
    def give_up(*_):
        raise TimeoutError("정규식이 끝나지 않음")
    before = signal.signal(signal.SIGALRM, give_up)
    signal.alarm(5)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


@pytest.mark.parametrize("text", [
    *(f"{head}{gap * (FULL - len(head) - len(tail))}{tail}" for gap in (" ", "\n", "\u3000")
      for head, tail in (("월급", "규정"), ("연차 며칠", "x"), ("휴가 신청 상태", "x"), ("신청한 건", "x"), ("출장비", "정산 됐어"))),
    filled("가", ""), filled(" 가", "x"), filled("월급 얼마 ", "x"), filled("연차 며칠 썼어 ", "x"),
    filled("휴가 신청 승인 결재 처리 진행 상태 ", "x"), filled("신청한 건 처리 상태 알려 줘 ", "x")])
def test_the_longest_question_never_holds_up_the_server(stuck, text):
    """규칙은 이벤트 루프에서 돌아 하나가 오래 걸리면 모든 요청이 멈춤. 공백 · 같은 글자 · 규칙의 말로 상한까지 채운 물음."""
    assert len(text) == FULL
    assert rule_time(text) < 0.05


def test_every_word_of_the_rules_repeated_to_the_limit_is_quick(stuck):
    for word in WORDS:
        for text in (filled(word, "x"), filled(word + " ", "x")):
            assert rule_time(text) < 0.05, text[:20]


@pytest.mark.parametrize("spaced", ["  미정산   전표\n 있어? ", "올해 연말정산\t\t환급액  얼마  나와?"])
def test_repeated_spaces_do_not_change_the_guide(spaced):
    assert notices(spaced) == notices(" ".join(spaced.split())) != []
