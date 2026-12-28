"""이번 질문의 개인정보를 가리는 함수 하나. 번호와 이름은 모두 지어낸 것."""
import asyncio
import unicodedata
from dataclasses import replace

import pytest
from readers import default_reader
from test_qa import FIN, RULES, SETTINGS, TODAY, FakeEngine, chunk, dictionary, result, stats  # noqa: F401 (고정물)

from rag_api.contracts.qa import QARequest
from rag_api.qa import service
from rag_api.settings.departments import QADepartments
from rag_api.shared.question_pii import without_pii
from rag_shared.policy.protection import Gate


@pytest.mark.parametrize("question, hidden", [
    ("900101-1234567 의 연차 규정은?", "[주민번호] 의 연차 규정은?"),
    ("９００１０１－１２３４５６７ 의 연차 규정은?", "[주민번호] 의 연차 규정은?"),  # 전각
    ("900101<!-- -->-1234567 의 연차 규정은?", "[주민번호] 의 연차 규정은?"),
    ("010-1234-5678 로 걸면 되나요?", "[연락처] 로 걸면 되나요?"),
    ("카드 4111-1111-1111-1111 과 010-1234-5678", "카드 [카드번호] 과 [연락처]"),  # 막을 종류와 가릴 종류가 함께
    (unicodedata.normalize("NFD", "홍길동 과장 연봉 5,200만 원이 맞나요?"), "홍길동 과장 연봉 [급여]이 맞나요?")])
def test_every_kind_is_hidden_and_nothing_is_refused(question, hidden):
    assert without_pii(question, SETTINGS.pii_policy, "t") == hidden


@pytest.mark.parametrize("question", ["연차는 며칠인가요?", "과장 연봉 상한은 5,200만 원인가요?", unicodedata.normalize("NFD", "연차 규정"), "제3조  2항은? <!-- 메모 -->"])
def test_a_question_without_personal_data_stays_as_it_came(question, caplog):
    assert without_pii(question, SETTINGS.pii_policy, "t") is question and not caplog.records


def test_a_suggested_question_with_a_number_still_leaves_grade_a_out():
    """추천 질문인지는 가리기 전의 글로 견줌: 가린 글로 견주면 다른 질문이 되어 A급이 답에 쓰임(22차 4-1)."""
    shown = "정산이 안 되면 010-1234-5678 로 물으면 되나요?"
    engine = FakeEngine(result([chunk("D-1")]))
    settings = replace(SETTINGS, qa_departments=QADepartments({}, {"FIN": [shown]}))
    for question, gate in ((shown, Gate.DERIVE), (shown + " 네", Gate.READ)):
        asyncio.run(service.answer(engine, None, RULES, settings, QARequest(question=question), default_reader(FIN), "t", TODAY, pool=None, ip=None))
        assert engine.queries[-1].gate is gate and engine.queries[-1].text == question.replace("010-1234-5678", "[연락처]")
