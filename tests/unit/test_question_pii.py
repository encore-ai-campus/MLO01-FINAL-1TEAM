"""질문의 개인정보를 가리는 함수 하나와, 가릴지를 정하는 설정 `input_pii_policy.questions`. 번호와 이름은 모두 지어낸 것."""
import asyncio
import unicodedata
from dataclasses import replace

import pytest
from readers import default_reader
from test_qa import FIN, RULES, SETTINGS, TODAY, FakeEngine, chunk, dictionary, result, stats  # noqa: F401 (고정물)

from rag_api.contracts.qa import QARequest
from rag_api.qa import service
from rag_api.qa.trail import AnswerTrail
from rag_api.settings.departments import QADepartments
from rag_api.shared.question_pii import without_pii
from rag_shared.policy.protection import Gate
from rag_shared.policy_settings import DEFAULTS, parse_setting

OFF, MASK = DEFAULTS["input_pii_policy"], parse_setting("input_pii_policy", {"questions": "mask"})


@pytest.mark.parametrize("question, hidden", [
    ("900101-1234567 의 연차 규정은?", "●●●●●●-●●●●●●● 의 연차 규정은?"),
    ("９００１０１－１２３４５６７ 의 연차 규정은?", "●●●●●●●●●●●●●● 의 연차 규정은?"),  # 전각
    ("900101<!-- -->-1234567 의 연차 규정은?", "●●●●●●●●-- --●-●●●●●●● 의 연차 규정은?"),
    ("010-1234-5678 로 걸면 되나요?", "●●●-●●●●-●●●● 로 걸면 되나요?"),
    ("카드 4111-1111-1111-1111 과 010-1234-5678", "카드 ●●●●-●●●●-●●●●-●●●● 과 ●●●-●●●●-●●●●"),  # 막을 종류와 가릴 종류가 함께
    (unicodedata.normalize("NFD", "홍길동 과장 연봉 5,200만 원이 맞나요?"), "홍길동 과장 연봉 ●●●●●● ●이 맞나요?")])
def test_every_kind_is_hidden_and_nothing_is_refused(question, hidden):
    assert without_pii(question, MASK, "t") == hidden


def test_by_default_the_question_is_used_as_written(caplog):
    question = "900101-1234567 과 010-1234-5678 의 연차 규정은?"
    with caplog.at_level("DEBUG"):
        assert without_pii(question, OFF, "t") is question and not caplog.records


def test_only_a_value_that_is_not_the_default_is_written():
    assert "questions" not in OFF.model_dump(mode="json") and "questions" not in OFF.model_dump_json()
    assert MASK.model_dump(mode="json") == OFF.model_dump(mode="json") | {"questions": "mask"}
    assert parse_setting("input_pii_policy", {"questions": "off"}) == OFF
    for wrong in ("on", None, True, ["mask"]):
        with pytest.raises(ValueError):
            parse_setting("input_pii_policy", {"questions": wrong})


@pytest.mark.parametrize("question", ["연차는 며칠인가요?", "과장 연봉 상한은 5,200만 원인가요?", unicodedata.normalize("NFD", "연차 규정"), "제3조  2항은? <!-- 메모 -->"])
def test_a_question_without_personal_data_stays_as_it_came(question, caplog):
    assert without_pii(question, MASK, "t") is question and not caplog.records


def test_a_suggested_question_with_a_number_still_leaves_grade_a_out():
    """추천 질문인지는 가리기 전의 글로 견줌: 가린 글로 견주면 다른 질문이 되어 A급이 답에 쓰임(22차 4-1)."""
    shown = "정산이 안 되면 010-1234-5678 로 물으면 되나요?"
    engine = FakeEngine(result([chunk("D-1")]))
    for policy, seen, question, gate in ((p, s, q, g) for p, s in ((OFF, "010-1234-5678"), (MASK, "●●●-●●●●-●●●●")) for q, g in ((shown, Gate.DERIVE), (shown + " 네", Gate.READ))):
        settings = replace(SETTINGS, pii_policy=policy, qa_departments=QADepartments({}, {"FIN": [shown]}))
        asyncio.run(service.answer(engine, None, RULES, settings, QARequest(question=question), default_reader(FIN), "t", TODAY, trail=AnswerTrail()))
        assert engine.queries[-1].gate is gate and engine.queries[-1].text == question.replace("010-1234-5678", seen)
