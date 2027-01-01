"""회사가 더한 낱말(설정 `question_words`)이 질문을 가르는 규칙에 더해지는지(rules.md)."""
import pytest
import yaml
from test_qa import RULES, dictionary  # noqa: F401 (고정물)
from test_rules import rules_file

from rag_api.qa.question import analyze
from rag_api.rules import values
from rag_shared.policy_settings import DEFAULTS, parse_setting

NONE = DEFAULTS["question_words"]


def words(**added):
    return parse_setting("question_words", NONE.model_dump() | added)


def read(question, rules):
    found = analyze(question, rules, {})
    return found.personal_lookup, found.case_status, found.guide, found.procedure


PERSONAL, NOTHING = (True, False, None, False), (False, False, None, False)
LEAVE = (True, False, "attendance", False)


@pytest.mark.parametrize("added, question, before, after", [
    ({"leave": ["안식월"]}, "안식월 며칠 남았어?", NOTHING, LEAVE),
    ({"leave": ["안식월"]}, "남은 안식월 알려줘", NOTHING, LEAVE),
    ({"leave": ["안식월"]}, "잔여 안식월은 며칠이야?", NOTHING, LEAVE),
    ({"leave": ["안식월"]}, "안식월 사용 내역 보여줘", NOTHING, LEAVE),
    ({"leave": ["안식월"]}, "안식월 신청 승인됐어?", NOTHING, (False, True, "approval", False)),  # 기본 낱말의 `휴가 신청 승인됐어?` 와 같음
    ({"leave": ["안식월"]}, "안식월 처리 상태 알려줘", NOTHING, (False, True, "attendance", False)),
    ({"leave": ["리프레시 데이"]}, "리프레시데이 며칠 썼어?", NOTHING, LEAVE),  # 띄어 쓴 자리는 붙여 써도
    ({"money": ["복지포인트"]}, "복지포인트 얼마야?", NOTHING, PERSONAL),
    ({"money": ["복지포인트"]}, "복지포인트 얼마 썼어?", NOTHING, PERSONAL),
    ({"case": ["워크숍 신청서"]}, "워크숍 신청서 처리 상태 알려줘", NOTHING, (False, True, None, False)),
    ({"procedure": ["진행 절차"]}, "워크숍 진행 절차가 궁금해요", NOTHING, (False, False, None, True)),
    ({"procedure": ["SOP"]}, "장비 반출 SOP 알려 주세요", NOTHING, (False, False, None, True)),
    # 규정을 묻는 물음은 개인 조회가 아님(안내의 이름은 개인 조회일 때만 쓰임)
    ({"leave": ["안식월"]}, "안식월은 며칠 전에 신청하나요?", NOTHING, (False, False, "attendance", False)), ({"money": ["복지포인트"]}, "복지포인트 지급 기준은?", NOTHING, NOTHING)])
def test_an_added_word_reads_like_the_words_that_were_there(added, question, before, after):
    assert read(question, RULES) == before
    assert read(question, values.with_words(RULES, words(**added))) == after


def test_words_are_only_added_and_read_letter_by_letter():
    more = values.with_words(RULES, words(leave=["(안|식)+"], procedure=["a.c", "[가-힣]+"]))
    for question in ("남은 연차 며칠이야?", "휴가 신청 승인됐어?", "법인카드 얼마 썼어?", "어떤 순서로 하나요?", "안식월 며칠 남았어?", "abc 규정은?"):
        assert read(question, more) == read(question, RULES)
    assert read("a.c 규정은?", more)[3]


def test_the_rules_are_built_once_for_each_saved_value():
    assert values.with_words(RULES, NONE) is RULES
    assert values.with_words(RULES, words(leave=["안식월"])) is values.with_words(RULES, words(leave=["안식월"]))


def test_a_company_file_without_names_takes_the_packaged_endings(tmp_path):
    """이 칸이 생기기 전에 만든 `RULES_PATH` 파일도 그대로 읽히고, 회사 낱말은 그 파일의 규칙에 더해짐."""
    old = yaml.safe_load(values.DEFAULT_PATH.read_text(encoding="utf-8"))["personal_values"][:1]
    del old[0]["name"]
    rules = values.load(rules_file(tmp_path, personal_values=old))
    assert len(rules.personal_values) == 1 and rules.ends == RULES.ends
    assert read("복지포인트 얼마야?", values.with_words(rules, words(money=["복지포인트"]))) == PERSONAL


@pytest.mark.parametrize("name", ["lefts", None, ["left"]])
def test_an_unknown_name_stops_the_start(tmp_path, name):
    with pytest.raises(ValueError, match=r"personal_values\[0\].name: left·used·amount·spent"):
        values.load(rules_file(tmp_path, personal_values=[{"name": name, "words": ["월급"], "then": ""}]))
