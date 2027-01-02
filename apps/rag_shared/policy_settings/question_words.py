"""`system_setting('question_words')` — 질문을 가르는 규칙(`rag_api/rules/rules.yaml`)에 회사가 더하는 낱말. 다음 질문부터 들음.

더하기만 하고 기본 낱말을 빼는 칸은 없음. 글자 그대로 보고 정규식으로 읽지 않음(띄어 쓴 자리는 붙여 써도 맞음). 어느 규칙에 들어가는지는 `rules/values.with_words`.
길이와 개수의 한계는 원문 없음: `auto_classify` 의 낱말과 같게 둠. 모든 칸이 필수(기본을 채우지 않음). DB CHECK(증분 20261231_10)와 판정이 같고 통합 시험이 견준다.
"""
from rag_shared.policy.who import PolicyModel
from rag_shared.policy_settings.auto_classify import Words


class QuestionWords(PolicyModel):
    leave: Words  # 휴가의 이름: 안식월
    money: Words  # 내 금액 · 내역의 이름: 복지포인트
    case: Words  # 처리 현황을 묻는 대상: 워크숍 신청서
    procedure: Words  # 절차를 묻는 말: 진행 절차


DEFAULT_QUESTION_WORDS = QuestionWords(leave=(), money=(), case=(), procedure=())
